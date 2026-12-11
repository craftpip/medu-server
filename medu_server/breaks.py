"""Breaks on MĒDU FM: the radio jockey's links and the ads, between the songs.

A break sits in a station's playout log like a song, with an id of its own (32 hex
characters, like a Jellyfin id) and a length. The apps play it as a track: the gateway
answers for its audio (see `audio`).

- A **link** is planned with a fixed length when the log is extended, minutes before it airs.
  Then, in the background, a language model writes it and ComfyUI speaks it, fitted to that
  length exactly. One that isn't ready when it airs is silence.
- An **ad** comes from the ad library. Ads don't depend on the songs around them, so each is
  made once (and again when it changes, or when its web search is due again) and airs at its
  real length.
"""
import asyncio
import hashlib
import json
import logging
import random
import re
import shutil
import subprocess
import time
import uuid

from fastapi import HTTPException

from .jellyfin import key, valid_id
from .rj import (
    BED_MOODS,
    LEAD_IN,
    LINK_KINDS,
    MUSIC,
    SAMPLE_RATE,
    STAGE,
    STING_SECONDS,
    TAIL,
    artists_of,
    decode,
    encode,
    produce,
    refusal,
    rest_of,
    talk_over,
    title_of,
    trimmed,
    words_for,
)

logger = logging.getLogger(__name__)

# How long to wait for a link still being made when an app asks for it.
WAIT_SECONDS = 25
RETRY_LEAD = 90  # a failed link is tried again only if it airs this many seconds from now
# Tries at a link that comes out too long or too short for its slot.
TRIES = 3
AD_SECONDS = (10, 60)
# Links are made only when they are this close to airing and someone is listening.
MAKE_AHEAD = 20 * 60


def rj_of(data):
    """A station's radio jockey settings, with defaults."""
    rj = dict(data.get("rj") or {})
    rj.setdefault("enabled", False)
    rj.setdefault("name", "")
    rj.setdefault("style", "classic")
    rj.setdefault("persona", "")
    rj.setdefault("prompt", "")
    rj.setdefault("kinds", ["link", "that_was", "coming_up", "station_id", "time_check"])
    rj.setdefault("every", 2)
    rj.setdefault("seconds", 15)
    rj.setdefault("voice_id", "")
    rj.setdefault("language", "English")
    rj.setdefault("cohosts", [])  # [{name, voice_id, persona}]: up to two more hosts
    rj.setdefault("music", True)  # the station's music under the hosts, once it is made
    rj.setdefault("music_style", "")  # what its music sounds like (else from its style)
    rj.setdefault("ident_voice_id", "")  # who shouts the station's name in its jingles
    # The music under the hosts: a mood of the bed library ("": the one for its style), or
    # "generated": music made for the station with ACE-Step.
    rj.setdefault("bed_mood", "")
    # How the hosts' last words go over the start of the next song, link kind by link kind:
    # {kind: {"over": seconds, "under": the song's level meanwhile, percent}}. A kind not
    # listed uses the station's own (`talk_over`, `talk_under`).
    rj.setdefault("mix", {})
    # Everyone on air, the lead first.
    rj["hosts"] = [{"name": rj["name"] or "the RJ", "voice_id": rj["voice_id"],
                    "persona": rj["persona"]},
                   *[h for h in rj["cohosts"] if h.get("name") and h.get("voice_id")]]
    return rj


def ads_of(data):
    ads = dict(data.get("ads") or {})
    ads.setdefault("enabled", False)
    ads.setdefault("every", 4)
    ads.setdefault("per_break", 2)
    ads.setdefault("ids", [])  # ads from the shared library (older); a station's own always air
    ads.setdefault("voice_id", "")  # the voice of its ads: else the RJ's
    ads.setdefault("style", "")  # how its ads sound, on top of the show prompt
    return ads


def version_of(ad):
    """What an ad's audio depends on: a new one is made when it changes."""
    data = {k: ad.get(k) for k in ("kind", "text", "rewrite", "query", "brief", "voice_id",
                                   "language", "seconds", "upload", "prompt", "web",
                                   "keywords", "spot")}
    if ad.get("music"):  # the music chosen for it (none before: old ads keep their version)
        data["music"] = ad["music"]
    if ad.get("music_level"):
        data["music_level"] = ad["music_level"]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:12]


def rj_music_room(sting):
    """Seconds a link's music plays without the hosts (before and after them)."""
    return (STING_SECONDS + 1.5 - 0.6 if sting else LEAD_IN) + TAIL


IDENTS = ["{frequency}! {name}!", "You're locked in to {frequency}, {name}!",
          "{name}! {frequency}!", "This is {name}!"]


def takes_of(state):
    """An ad's takes, oldest first: [{path, seconds, text, sources, keyword, made}]. Older
    versions kept one, as `path` and `seconds`."""
    if state.get("takes"):  # never one where the language model wrote a refusal
        return [t for t in state["takes"] if not refusal(t.get("text", ""))]
    if state.get("path") and state.get("status") == "ready":
        return [{"path": state["path"], "seconds": state.get("seconds") or 0,
                 "text": state.get("text", ""), "sources": state.get("sources", []),
                 "made": state.get("made") or 0}]
    return []


HISTORY_KEPT = 30  # takes of an ad, and jingles of a station, kept after they leave the air


def every_hours(data):
    """How often an ad gets a new take, in hours (0: never)."""
    if data.get("every_hours") is not None:
        return data["every_hours"]
    if data.get("kind") in ("search", "ai") and data.get("refresh_days"):
        return data["refresh_days"] * 24  # older ads said it in days
    return 0


def spoken_frequency(frequency):
    """95.5 as a host says it: "Ninety-five point five"."""
    match = re.fullmatch(r"\s*(\d{2,3})(?:\.(\d))?\s*(fm|FM)?\s*", frequency or "")
    if not match:
        return frequency or ""
    ones = ["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
    teens = ["ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
             "seventeen", "eighteen", "nineteen"]
    tens = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty",
            "ninety"]
    def say(n):
        if n >= 100:
            return "one oh " + ones[n % 10] if n < 110 else "one " + say(n - 100)
        if n < 10:
            return ones[n] or "zero"
        if n < 20:
            return teens[n - 10]
        return tens[n // 10] + ("-" + ones[n % 10] if n % 10 else "")
    out = say(int(match[1]))
    if match[2] is not None:
        out += " point " + (ones[int(match[2])] or "oh")
    return out[0].upper() + out[1:]


def duration_of(ffmpeg, path):
    """An audio file's length in seconds (0 if it can't be read)."""
    run = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True,
                         timeout=60)
    match = re.search(rb"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", run.stderr)
    return int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3]) if match else 0.0


def sting_from(ffmpeg, track, path, seconds=STING_SECONDS):
    """A jingle's sting from a music track: its first `seconds` (after any silence), fading
    out."""
    run = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(track), "-vn", "-af",
                          "silenceremove=start_periods=1:start_threshold=-40dB,"
                          f"atrim=0:{seconds},afade=t=out:st={seconds - 1.4}:d=1.4,"
                          "loudnorm=I=-14:TP=-1.5:LRA=11", "-ar", str(SAMPLE_RATE), "-ac", "2",
                          "-b:a", "192k", "-f", "mp3", str(path)], capture_output=True,
                         timeout=120)
    if run.returncode:
        raise HTTPException(500, "A jingle's music couldn't be cut: "
                            + run.stderr.decode(errors="replace")[-200:])
    return path


def jingle(ffmpeg, voice_pcm, sting, path):
    """A jingle: `sting` (music) with the voice shouting the station's name over it."""
    stereo = f"aformat=sample_rates={SAMPLE_RATE}:channel_layouts=stereo"
    graph = (f"[0:a]{stereo},adelay=350|350,volume=1.6[v];[1:a]{stereo},volume=0.8[m];"
             "[m][v]amix=inputs=2:normalize=0:duration=longest,"
             "loudnorm=I=-14:TP=-1.5:LRA=11")
    run = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "s16le", "-ar", str(SAMPLE_RATE),
                          "-ac", "1", "-i", "pipe:0", "-i", str(sting), "-filter_complex",
                          graph, "-b:a", "192k", "-f", "mp3", str(path)], input=voice_pcm,
                         capture_output=True, timeout=120)
    if run.returncode:
        raise HTTPException(500, "The jingle couldn't be mixed: "
                            + run.stderr.decode(errors="replace")[-200:])
    return path


FILLERS = ["Thanks for spending your time with us.", "Stay right here, there's plenty more "
           "coming up.", "Great music, all day and all night.", "Turn it up a little.",
           "Good to have you with us.", "Don't go anywhere."]


def fallback_link(station, before, after, seconds=0):
    """What the RJ says when the language model can't be reached: names and the station,
    and station lines to fill about `seconds`."""
    where = " ".join(filter(None, [station.get("frequency"), station.get("name")]))
    said = []
    if before:
        song = before[-1]
        said.append(f"That was {title_of(song)}, by {artists_of(song)}!")
    if after:
        said.append(f"Coming up, {title_of(after)}, by {artists_of(after)}!")
    said.append(f"You're listening to {where}.")
    fillers = iter(random.sample(FILLERS, len(FILLERS)))
    while len(" ".join(said).split()) < words_for(seconds) * 0.75:
        line = next(fillers, None)
        if not line:
            break
        said.insert(len(said) - 1, line)
    return " ".join(said)


class Breaks:
    def __init__(self, catalogue, jellyfin, ai):
        self.catalogue, self.jellyfin, self.ai = catalogue, jellyfin, ai
        self.tasks = {}  # break or ad id -> the task making it
        self.stages = {}  # what each of those is doing now: {id: {stage, since, started}}
        self.lengths = {}  # bed library files' lengths in seconds
        self.rng = random.Random()
        self.clock = time.time  # tests move it (FM shares its clock)
        with catalogue.db() as db:
            db.executescript("""
                -- kind: link or ad. data: what a link is about, or which ad. status:
                -- planned, making, ready, failed. path: its MP3 once ready.
                -- What the studio had someone say, kept to hear and air again.
                CREATE TABLE IF NOT EXISTS fm_talks (
                    id TEXT PRIMARY KEY, station_id TEXT NOT NULL, made REAL NOT NULL,
                    text TEXT NOT NULL, speaker TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL DEFAULT '', path TEXT NOT NULL, seconds REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS fm_breaks (
                    id TEXT PRIMARY KEY, station_id TEXT NOT NULL, kind TEXT NOT NULL,
                    start REAL NOT NULL, seconds REAL NOT NULL, data TEXT NOT NULL,
                    status TEXT NOT NULL, path TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS fm_breaks_station ON fm_breaks(station_id, start);
                -- data: the ad's settings; state: {status, version, text, sources, seconds,
                -- path, made, error}
                CREATE TABLE IF NOT EXISTS fm_ads (
                    id TEXT PRIMARY KEY, data TEXT NOT NULL, state TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL
                );
            """)
            db.execute("CREATE TABLE IF NOT EXISTS fm_music (station_id TEXT PRIMARY KEY, "
                       "state TEXT NOT NULL)")
            if "tries" not in {c["name"] for c in db.execute("PRAGMA table_info(fm_breaks)")}:
                db.execute("ALTER TABLE fm_breaks ADD COLUMN tries INTEGER NOT NULL DEFAULT 0")
            if "station_id" not in {c["name"] for c in db.execute("PRAGMA table_info(fm_ads)")}:
                # Ads belong to a station ('': the shared library of older versions).
                db.execute("ALTER TABLE fm_ads ADD COLUMN station_id TEXT NOT NULL DEFAULT ''")
            self.known = {key(r[0]) for r in db.execute("SELECT id FROM fm_breaks")}
            # Links being made when the server last stopped: made again.
            db.execute("UPDATE fm_breaks SET status='planned' WHERE status='making'")

    @property
    def audio_dir(self):
        return self.ai.audio_dir

    # ------------------------------------------------------------------ planning

    def is_break(self, item_id):
        return key(item_id) in self.known

    def link_lengths(self, station_id):
        """How long the sound of each of the station's links is: {id: seconds}."""
        with self.catalogue.db() as db:
            return {key(r[0]): r[1] for r in db.execute(
                "SELECT id, seconds FROM fm_breaks WHERE station_id=? AND kind='link'",
                (station_id,))}

    def ids(self, db, station_id):
        """The station's breaks: {id: kind}."""
        return {key(r[0]): r[1] for r in db.execute(
            "SELECT id, kind FROM fm_breaks WHERE station_id=?", (station_id,))}

    def can_talk(self, rj):
        """Whether a station's RJ can go on air: there is a voice to speak with."""
        voice = self.ai.voice(rj.get("voice_id")) if rj.get("voice_id") else None
        return bool((voice and voice.get("ready")) or self.ai.default_voice()) \
            and bool(self.ai.settings()["comfyui"]["url"])

    def next_kind(self, rj, last_kind):
        kinds = [k for k in rj["kinds"] if k in LINK_KINDS] or ["link"]
        fresh = [k for k in kinds if k != last_kind] or kinds
        return self.rng.choice(fresh)

    def link_mix(self, station_id):
        """The kind of each of the station's links: {id: kind}."""
        with self.catalogue.db() as db:
            return {key(r[0]): json.loads(r[1]).get("kind") for r in db.execute(
                "SELECT id, data FROM fm_breaks WHERE station_id=? AND kind='link'",
                (station_id,))}

    def plan_link(self, db, station_id, start, rj, before, after, last_kind):
        """A link in the log at `start`: its (id, seconds, kind). `before`: the songs played
        since the last link (ids, oldest first); `after`: the next song's id."""
        break_id = uuid.uuid4().hex
        seconds = float(rj["seconds"])
        data = {"kind": self.next_kind(rj, last_kind), "before": before[-4:], "after": after}
        db.execute("INSERT INTO fm_breaks (id, station_id, kind, start, seconds, data, status) "
                   "VALUES (?, ?, 'link', ?, ?, ?, 'planned')",
                   (break_id, station_id, start, seconds, json.dumps(data)))
        self.known.add(break_id)
        return break_id, seconds, data["kind"]

    def plan_ads(self, db, station_id, start, ads, recent):
        """The ads of an ad break starting at `start`: [(id, seconds)], none if no ad is
        ready: the station's own ads (and any it picked from the shared library). `recent`:
        ad takes heard lately, played again only if there is nothing else. An ad with
        several takes (one made from the web every few hours) airs its newest take not
        heard lately."""
        ready = [a for a in self._ads(db) if takes_of(a["state"])
                 and a["data"].get("enabled", True)
                 and (a["station_id"] == station_id or a["id"] in ads["ids"])]
        def fresh_take(ad):
            return next((t for t in reversed(takes_of(ad["state"]))
                         if t["path"] not in recent), None)
        fresh = [a for a in ready if fresh_take(a)]
        stale = [a for a in ready if a not in fresh]
        chosen = self.rng.sample(fresh, min(len(fresh), ads["per_break"]))
        chosen += self.rng.sample(stale, min(len(stale), ads["per_break"] - len(chosen)))
        out = []
        for ad in chosen:
            take = fresh_take(ad) or self.rng.choice(takes_of(ad["state"]))
            break_id = uuid.uuid4().hex
            seconds = float(take["seconds"])
            db.execute("INSERT INTO fm_breaks (id, station_id, kind, start, seconds, data, "
                       "status, path, text) VALUES (?, ?, 'ad', ?, ?, ?, 'ready', ?, ?)",
                       (break_id, station_id, start, seconds,
                        json.dumps({"ad": ad["id"], "name": ad["data"]["name"],
                                    "spot": ad["data"].get("spot", "ad")}),
                        take["path"], take.get("text", "")))
            self.known.add(break_id)
            out.append((break_id, seconds))
            start += seconds
        return out

    def recent_links(self, station_id, count=4):
        """What the station's last links said (newest first), so the next says something
        new."""
        if not station_id:
            return []
        with self.catalogue.db() as db:
            rows = db.execute("SELECT text FROM fm_breaks WHERE station_id=? AND kind='link' "
                              "AND status='ready' AND text!='' ORDER BY start DESC LIMIT ?",
                              (station_id, count)).fetchall()
        return [r[0] for r in rows]

    def recent_ads(self, db, station_id):
        """The ad takes heard lately on the station (their audio)."""
        rows = db.execute("SELECT path FROM fm_breaks WHERE station_id=? AND kind='ad' "
                          "ORDER BY start DESC LIMIT 8", (station_id,))
        return {r[0] for r in rows}

    def last_kind(self, db, station_id):
        row = db.execute("SELECT data FROM fm_breaks WHERE station_id=? AND kind='link' "
                         "ORDER BY start DESC LIMIT 1", (station_id,)).fetchone()
        return json.loads(row[0]).get("kind") if row else None

    def forget(self, db, station_id, after=None, before=None):
        """Remove a station's breaks starting after `after`, or ending before `before`, or
        all of them; their links' audio too."""
        where, args = "station_id=?", [station_id]
        if after is not None:
            # What plays over the station isn't part of the plan: it stays.
            where += " AND start>? AND kind!='over'"
            args.append(after)
        if before is not None:
            where += " AND start+seconds<?"
            args.append(before)
        rows = db.execute(f"SELECT id, kind, path FROM fm_breaks WHERE {where}",
                          args).fetchall()
        for row in rows:
            self.known.discard(key(row[0]))
            task = self.tasks.pop(row[0], None)
            if task:
                task.cancel()
            if row[2] and (row[1] == "link" or (row[1] == "over" and row[2].startswith("links/"))):
                (self.audio_dir / row[2]).unlink(missing_ok=True)
        db.execute(f"DELETE FROM fm_breaks WHERE {where}", args)

    def follow(self, job_id):
        """From here on in this task, each step of the work is noted for the dashboard."""
        started = time.time()

        def tell(text):
            self.stages[job_id] = {"stage": text, "since": int(time.time() * 1000),
                                   "started": int(started * 1000)}
        STAGE.set(tell)
        tell("Starting")

    def progress(self, job_id):
        if job_id not in self.tasks or job_id not in self.stages:
            return None
        return {**self.stages[job_id], "now": int(time.time() * 1000)}

    # ------------------------------------------------------------------ the studio
    # Breaks put on air by hand, and the upkeep of links when the schedule is changed.

    def _insert(self, db, station_id, kind, seconds, data, status, path="", text=""):
        break_id = uuid.uuid4().hex
        db.execute("INSERT INTO fm_breaks (id, station_id, kind, start, seconds, data, "
                   "status, path, text) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?)",
                   (break_id, station_id, kind, seconds, json.dumps(data), status, path, text))
        self.known.add(break_id)
        return break_id, seconds

    def air_ad(self, db, station_id, ad_id):
        """One of the station's ads (its newest take), as a break to put on air."""
        ad = self._ad(ad_id)
        takes = takes_of(ad["state"])
        if not takes or ad["station_id"] not in ("", station_id):
            raise HTTPException(409, "That ad isn't ready to play.")
        take = takes[-1]
        return self._insert(db, station_id, "ad", float(take["seconds"]),
                            {"ad": ad_id, "name": ad["data"]["name"],
                             "spot": ad["data"].get("spot", "ad")}, "ready", take["path"],
                            take.get("text", ""))

    def air_jingle(self, db, station_id, index=None):
        """One of the station's jingles, as a break to put on air."""
        jingles = self.music(station_id).get("jingles") or []
        if not jingles:
            raise HTTPException(409, "This station has no jingles yet: make them first.")
        pick = jingles[index % len(jingles)] if index is not None else self.rng.choice(jingles)
        seconds = duration_of(self.ai.ffmpeg, self.audio_dir / pick["path"]) or STING_SECONDS
        return self._insert(db, station_id, "ad", round(seconds, 3),
                            {"name": "Jingle", "spot": "jingle"}, "ready", pick["path"],
                            pick.get("text", ""))

    async def speak(self, identity, station_id, station, text):
        """Words for the hosts to say, spoken now exactly as given ("Zara: …" lines for
        several hosts), over the station's music: what `air_words` puts on air."""
        break_id = uuid.uuid4().hex
        # At its own length: the words, with the music a moment before and after.
        _, path = await self.link(identity, station, {"kind": "say", "say": text}, None,
                                  f"links/{break_id}.mp3", station_id)
        seconds = round(await asyncio.to_thread(
            duration_of, self.ai.ffmpeg, self.audio_dir / path), 3)
        if seconds < 1:
            raise HTTPException(502, "That couldn't be spoken: try again.")
        return {"id": break_id, "seconds": seconds, "text": text, "path": path}

    async def speak_plain(self, station, text):
        """Words for the hosts to say with no music of their own, to play over what is on
        air: what `air_words` takes."""
        from .rj import encode
        break_id = uuid.uuid4().hex
        path = f"links/{break_id}.mp3"
        pcm = await self.words(station, text)
        (self.audio_dir / "links").mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(encode, self.ai.ffmpeg, pcm, self.audio_dir / path)
        seconds = round(await asyncio.to_thread(
            duration_of, self.ai.ffmpeg, self.audio_dir / path), 3)
        if seconds < 0.5:
            raise HTTPException(502, "That couldn't be spoken: try again.")
        return {"id": break_id, "seconds": seconds, "text": text, "path": path}

    # ------------------------------------------------------------------ talks
    # Words the studio has someone say: spoken once, kept (the last 30 for a station), and
    # put on air from there as often as wanted, over the station or on its schedule.

    def talks(self, station_id):
        with self.catalogue.db() as db:
            rows = db.execute("SELECT id, made, text, speaker, name, seconds FROM fm_talks "
                              "WHERE station_id=? ORDER BY made DESC", (station_id,)).fetchall()
        return [{"id": r[0], "made": int(r[1] * 1000), "text": r[2], "speaker": r[3],
                 "name": r[4], "seconds": r[5]} for r in rows]

    async def make_talk(self, station_id, station, text, speaker="", name=""):
        """`text` spoken by the station's hosts (`station` as `fm.spoken_by` gives it for
        another speaker), kept among the station's talks."""
        spoken = await self.speak_plain(station, text)
        folder = self.audio_dir / "talks"
        folder.mkdir(parents=True, exist_ok=True)
        path = f"talks/{spoken['id']}.mp3"
        (self.audio_dir / spoken["path"]).replace(self.audio_dir / path)
        with self.catalogue.db() as db:
            db.execute("INSERT INTO fm_talks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (spoken["id"], station_id, time.time(), text, speaker, name, path,
                        spoken["seconds"]))
            old = db.execute("SELECT id, path FROM fm_talks WHERE station_id=? ORDER BY made "
                             "DESC LIMIT -1 OFFSET ?", (station_id, HISTORY_KEPT)).fetchall()
            for talk_id, gone in old:
                db.execute("DELETE FROM fm_talks WHERE id=?", (talk_id,))
                (self.audio_dir / gone).unlink(missing_ok=True)
        return next(t for t in self.talks(station_id) if t["id"] == spoken["id"])

    def _talk(self, db, station_id, talk_id):
        row = db.execute("SELECT path, seconds, text FROM fm_talks WHERE station_id=? AND id=?",
                         (station_id, talk_id or "")).fetchone()
        if not row or not (self.audio_dir / row[0]).is_file():
            raise HTTPException(404, "That isn't among the station's talks any more.")
        return row

    def talk_file(self, station_id, talk_id):
        with self.catalogue.db() as db:
            return self.audio_dir / self._talk(db, station_id, talk_id)[0]

    def delete_talk(self, station_id, talk_id):
        with self.catalogue.db() as db:
            path = self._talk(db, station_id, talk_id)[0]
            db.execute("DELETE FROM fm_talks WHERE id=?", (talk_id,))
        (self.audio_dir / path).unlink(missing_ok=True)

    def air_talk(self, db, station_id, talk_id):
        """One of the station's talks, as a break to put on air (a copy: the talk stays)."""
        path, seconds, text = self._talk(db, station_id, talk_id)
        break_id = uuid.uuid4().hex
        (self.audio_dir / "links").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.audio_dir / path, self.audio_dir / f"links/{break_id}.mp3")
        return self.air_words(db, station_id, {"id": break_id, "seconds": seconds, "text": text,
                                               "path": f"links/{break_id}.mp3"})

    def air_over(self, db, station_id, break_id, start, duck, name):
        """A break made ready to air (`air_ad`, `air_jingle`, `air_words`) is played over
        the station instead, from `start`, the station's own sound at `duck` (0 to 1) of
        its level meanwhile. It is no part of the schedule."""
        row = db.execute("SELECT kind, data FROM fm_breaks WHERE id=?", (break_id,)).fetchone()
        data = {**json.loads(row[1]), "duck": duck, "was": row[0], "title": name}
        db.execute("UPDATE fm_breaks SET kind='over', start=?, data=? WHERE id=?",
                   (start, json.dumps(data), break_id))

    def overs(self, station_id, now, db=None):
        """What plays over the station now or soon: [{id, start (ms), seconds, duck,
        name}], for the apps to play on top of what is on air."""
        query = ("SELECT id, start, seconds, data, text FROM fm_breaks WHERE station_id=? "
                 "AND kind='over' AND start+seconds>? ORDER BY start")
        if db is None:
            with self.catalogue.db() as own:
                rows = own.execute(query, (station_id, now)).fetchall()
        else:
            rows = db.execute(query, (station_id, now)).fetchall()
        out = []
        for row in rows:
            data = json.loads(row[3])
            out.append({"id": row[0], "start": int(row[1] * 1000), "seconds": row[2],
                        "duck": data.get("duck", 0.3), "name": data.get("title") or "On air",
                        "text": row[4] or ""})
        return out

    def cast(self, station):
        """The station's lead voice and its hosts' voices by name: (voice, voices, rj)."""
        rj = rj_of(station)
        voice = (self.ai.voice(rj["voice_id"]) if rj["voice_id"] else None) \
            or self.ai.default_voice()
        if not voice or not voice.get("ready"):
            raise HTTPException(409, "Make a voice for the RJ first.")
        voices = {rj["hosts"][0]["name"]: voice}
        for host in rj["hosts"][1:]:
            other = self.ai.voice(host["voice_id"])
            if other and other.get("ready") and host["name"] not in voices:
                voices[host["name"]] = other
        return voice, voices, rj

    async def words(self, station, text):
        """`text` spoken by the station's hosts, as PCM (no music)."""
        voice, voices, rj = self.cast(station)
        return await self.ai.voices_pcm(voice, text, rj["language"], rj["style"],
                                        voices if len(voices) > 1 else None)

    async def song_file(self, identity, item_id):
        """A song's audio from Jellyfin, as a file here (kept a few hours)."""
        folder = self.audio_dir / "songs"
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.iterdir():
            if old.is_file() and time.time() - old.stat().st_mtime > 6 * 3600:
                old.unlink(missing_ok=True)
        path = folder / f"src-{valid_id(item_id)}"
        if path.is_file() and path.stat().st_size > 1000:
            return path
        part = folder / f".{uuid.uuid4().hex}"
        try:
            async with self.jellyfin.client.stream(
                    "GET", f"{self.jellyfin.settings.jellyfin_url}/Audio/{valid_id(item_id)}"
                    "/stream", params={"static": "true"}, headers=identity.headers,
                    timeout=300) as response:
                response.raise_for_status()
                with part.open("wb") as out:
                    async for chunk in response.aiter_bytes():
                        out.write(chunk)
            part.replace(path)
        except Exception:
            part.unlink(missing_ok=True)
            raise HTTPException(502, "The song's audio couldn't be read from Jellyfin.") \
                from None
        return path

    def source_of(self, db, item_id):
        """What is really playing as `item_id`: (the song's Jellyfin id, how far into it
        the item starts). A song carried on after the hosts talked over it is its rest.
        (None, 0) for a link or an ad."""
        row = db.execute("SELECT kind, data FROM fm_breaks WHERE lower(id)=?",
                         (key(item_id),)).fetchone()
        if not row:
            return item_id, 0.0
        if row[0] != "song":
            return None, 0.0
        data = json.loads(row[1])
        return data["item"], float(data["offset"])

    async def over(self, db, station_id, pcm, text, source, song, at):
        """The hosts (PCM) over `song` (its Jellyfin item; `source` its audio file) from
        `at` seconds into it, and the rest of the song after them, as two breaks ready to
        go on air: [(id, seconds), (id, seconds)]."""
        talk_id, rest_id = uuid.uuid4().hex, uuid.uuid4().hex
        talk_path, rest_path = f"links/{talk_id}.mp3", f"songs/{rest_id}.mp3"
        gain = song.get("NormalizationGain")  # the apps play the song this much quieter
        length = await asyncio.to_thread(talk_over, self.ai.ffmpeg, pcm, source,
                                         self.audio_dir / talk_path, at, gain or 0.0)
        await asyncio.to_thread(rest_of, self.ai.ffmpeg, source, self.audio_dir / rest_path,
                                at + length)
        length = await asyncio.to_thread(duration_of, self.ai.ffmpeg,
                                         self.audio_dir / talk_path) or length
        rest = await asyncio.to_thread(duration_of, self.ai.ffmpeg, self.audio_dir / rest_path)
        if rest < 1:
            raise HTTPException(409, "The song is about to end: say it next instead.")
        about = {k: song.get(k) for k in ("Name", "Artists", "AlbumArtist", "Album", "AlbumId",
                                          "AlbumPrimaryImageTag") if song.get(k)}
        insert = ("INSERT INTO fm_breaks (id, station_id, kind, start, seconds, data, status, "
                  "path, text) VALUES (?, ?, ?, 0, ?, ?, 'ready', ?, ?)")
        db.execute(insert, (talk_id, station_id, "link", round(length, 3), json.dumps(
            {"kind": "say", "say": text, "over": song["Id"], "gain": gain, "before": [],
             "after": None}),
            talk_path, text))
        db.execute(insert, (rest_id, station_id, "song", round(rest, 3), json.dumps(
            {"item": song["Id"], "offset": at + length, "about": about, "gain": gain}),
            rest_path, ""))
        self.known.update((talk_id, rest_id))
        return [(talk_id, round(length, 3)), (rest_id, round(rest, 3))]

    def air_words(self, db, station_id, spoken):
        db.execute("INSERT INTO fm_breaks (id, station_id, kind, start, seconds, data, "
                   "status, path, text) VALUES (?, ?, 'link', 0, ?, ?, 'ready', ?, ?)",
                   (spoken["id"], station_id, spoken["seconds"],
                    json.dumps({"kind": "say", "say": spoken["text"], "before": [],
                                "after": None}), spoken["path"], spoken["text"]))
        self.known.add(spoken["id"])
        return spoken["id"], spoken["seconds"]

    def drop(self, db, ids):
        """Breaks taken off the schedule."""
        for break_id in ids:
            row = db.execute("SELECT kind, path FROM fm_breaks WHERE id=?",
                             (break_id,)).fetchone()
            task = self.tasks.pop(break_id, None)
            if task:
                task.cancel()
            if row and row[0] in ("link", "song") and row[1]:
                (self.audio_dir / row[1]).unlink(missing_ok=True)
            db.execute("DELETE FROM fm_breaks WHERE id=?", (break_id,))
            self.known.discard(key(break_id))

    def retime(self, db, station_id, entries, now):
        """The schedule was changed to `entries` [(start, item, seconds)]: breaks take their
        new times, and a link whose songs changed (it would announce the wrong one) is
        written again, if there is time."""
        kinds = self.ids(db, station_id)
        run = []  # the songs since the last link
        for n, (start, item_id, _) in enumerate(entries):
            if key(item_id) not in kinds:
                run.append(item_id)
                continue
            was = db.execute("SELECT start FROM fm_breaks WHERE id=?", (item_id,)).fetchone()
            db.execute("UPDATE fm_breaks SET start=? WHERE id=?", (start, item_id))
            if kinds[key(item_id)] != "link":
                continue
            row = db.execute("SELECT data, status FROM fm_breaks WHERE id=?",
                             (item_id,)).fetchone()
            data = json.loads(row[0])
            if data.get("kind") == "say":  # the studio's own words: about no song
                continue
            # A time check says the time it airs at: moved by a minute, it is said again.
            if (data.get("kind") == "time_check" and was and abs(start - was[0]) >= 60
                    and start > now + 45 and row[1] != "making"):
                db.execute("UPDATE fm_breaks SET status='planned', tries=0 WHERE id=?",
                           (item_id,))
            after = next((e[1] for e in entries[n + 1:] if key(e[1]) not in kinds), None)
            if n > 0 and run and (
                    data.get("after") != after or data.get("before", [])[-1:] != run[-1:]):
                data.update(before=run[-4:] or data.get("before", []), after=after)
                if start > now + 45 and row[1] != "making":
                    db.execute("UPDATE fm_breaks SET data=?, status='planned', tries=0 "
                               "WHERE id=?", (json.dumps(data), item_id))
            run = []

    # ------------------------------------------------------------------ links

    def make_links(self, identity, station_id, station):
        """Start making the station's planned links, in the background."""
        with self.catalogue.db() as db:
            # Planned links, and failed ones (ComfyUI was down, say) while there is still
            # time to make them, a few tries each.
            now = self.clock()
            rows = db.execute("SELECT id FROM fm_breaks WHERE station_id=? AND kind='link' "
                              "AND start<? AND (status='planned' OR (status='failed' AND "
                              "start>? AND tries<?))",
                              (station_id, now + MAKE_AHEAD, now + RETRY_LEAD,
                               TRIES)).fetchall()
        for row in rows:
            if row[0] not in self.tasks:
                self.tasks[row[0]] = asyncio.create_task(
                    self._make_link(identity, row[0], station))

    def _set(self, break_id, **values):
        names = ", ".join(f"{k}=?" for k in values)
        with self.catalogue.db() as db:
            db.execute(f"UPDATE fm_breaks SET {names} WHERE id=?", (*values.values(), break_id))

    async def _make_link(self, identity, break_id, station):
        self.follow(break_id)
        try:
            with self.catalogue.db() as db:
                row = db.execute("SELECT * FROM fm_breaks WHERE id=?", (break_id,)).fetchone()
            if not row:
                return
            self._set(break_id, status="making")
            with self.catalogue.db() as db:
                db.execute("UPDATE fm_breaks SET tries=tries+1 WHERE id=?", (break_id,))
            text, path = await self.link(identity, station, json.loads(row["data"]),
                                         row["seconds"], f"links/{break_id}.mp3",
                                         row["station_id"], at=row["start"])
            with self.catalogue.db() as db:
                if db.execute("SELECT 1 FROM fm_breaks WHERE id=?", (break_id,)).fetchone():
                    db.execute("UPDATE fm_breaks SET status='ready', path=?, text=? WHERE id=?",
                               (path, text, break_id))
                else:  # replanned meanwhile
                    (self.audio_dir / path).unlink(missing_ok=True)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            known = isinstance(error, HTTPException) and isinstance(error.detail, str)
            if not known:
                logger.exception("Could not make FM link %s", break_id)
            else:
                logger.warning("Could not make FM link %s: %s", break_id, error.detail)
            self._set(break_id, status="failed",
                      error=error.detail if known else "The link couldn't be made.")
        finally:
            self.tasks.pop(break_id, None)

    async def link(self, identity, station, data, seconds, name, station_id="", at=None):
        """Write and speak one link into audio/`name`, fitted to `seconds`: (text, name)."""
        rj = rj_of(station)
        voice = (self.ai.voice(rj["voice_id"]) if rj["voice_id"] else None) \
            or self.ai.default_voice()
        if not voice or not voice.get("ready"):
            raise HTTPException(409, "Make a voice for the RJ first.")
        voices = {rj["hosts"][0]["name"]: voice}
        for host in rj["hosts"][1:]:
            other = self.ai.voice(host["voice_id"])
            if other and other.get("ready") and host["name"] not in voices:
                voices[host["name"]] = other
        rj["hosts"] = [h for h in rj["hosts"] if h["name"] in voices]
        bed, bed_at, sting = self.music_for(station, data.get("kind", "link"), station_id)
        ids = [*data.get("before", []), *([data["after"]] if data.get("after") else [])]
        items = {key(i["Id"]): i for i in await self.jellyfin.hydrate(identity, ids)} \
            if ids else {}
        before = [items[key(i)] for i in data.get("before", []) if key(i) in items]
        after = items.get(key(data.get("after") or ""))
        kind = data.get("kind", "link")
        notes = ""
        if kind == "artist_story":
            notes = await self.ai.artist_notes(after or (before[-1] if before else None))
        elif kind == "news":
            brief = rj["prompt"] or station.get("description") or "music news"
            try:
                notes = await self.ai.web_notes(await self.ai.query_for(brief))
            except HTTPException as error:
                logger.warning("FM news link without the web: %s", error.detail)
            if not notes:
                kind = "joke"  # nothing found: something light instead
        words, text = None, None
        if kind == "say":  # the studio's own words, as given
            text = data.get("say") or ""
            said, made = await self.ai.render(voice, text, self.audio_dir / name, seconds,
                                              rj["language"], rj["style"], bed, sting,
                                              voices if len(voices) > 1 else None, bed_at)
            if not made:
                raise HTTPException(422, "That is too much to say in the time: make it "
                                    "shorter.")
            return text, name
        for attempt in range(TRIES):
            # With music, it plays alone a moment before and after the hosts.
            talk = seconds - (rj_music_room(sting) if bed else 0)
            words = words or words_for(talk, len(voices))
            try:
                text = await self.ai.write_link(station, {**rj, "seconds": round(talk)}, kind,
                                                before, after, notes=notes, words=words,
                                                recent=self.recent_links(station_id),
                                                moment=time.localtime(at) if at else None)
            except HTTPException as error:
                logger.warning("FM link written without the language model: %s", error.detail)
                text = fallback_link(station, before, after, talk)
            said, made = await self.ai.render(voice, text, self.audio_dir / name, seconds,
                                              rj["language"], rj["style"], bed, sting,
                                              voices if len(voices) > 1 else None, bed_at)
            # Too short is fine over music (it plays on); without, it leaves a silence.
            if made and (bed or said >= seconds * 0.7 or attempt == TRIES - 1):
                return text, name
            # Too long to fit, or so short it would leave a long silence: again, nearer.
            words = max(6, round(len(text.split()) * talk * 0.92 / max(said, 0.5)))
        # Still too long after every try: just the names, which always fit.
        logger.warning("FM link too long after %d tries (%.0f s of talk for %.0f s): names "
                       "only", TRIES, said, talk)
        text = fallback_link(station, before[-1:], after)
        _, made = await self.ai.render(voice, text, self.audio_dir / name, seconds,
                                       rj["language"], rj["style"], bed, sting, bed_at=bed_at)
        if not made:
            raise HTTPException(500, "The link doesn't fit its slot; make the slot longer.")
        return text, name

    # ------------------------------------------------------------------ the station's music
    # Made once per station, in one ComfyUI job (the music model is slow to load): beds the
    # hosts talk over, and jingles: a sting with the station's name shouted over it.

    def music(self, station_id):
        with self.catalogue.db() as db:
            row = db.execute("SELECT state FROM fm_music WHERE station_id=?",
                             (station_id,)).fetchone()
        state = json.loads(row[0]) if row else {"status": "none"}
        state["making"] = f"music:{station_id}" in self.tasks
        state["progress"] = self.progress(f"music:{station_id}")
        return state

    def _music_state(self, station_id, state):
        with self.catalogue.db() as db:
            db.execute("INSERT INTO fm_music (station_id, state) VALUES (?, ?) ON CONFLICT"
                       "(station_id) DO UPDATE SET state=excluded.state",
                       (station_id, json.dumps(state)))

    def make_music(self, station_id, station):
        task = f"music:{station_id}"
        if task not in self.tasks:
            self.tasks[task] = asyncio.create_task(self._make_music(station_id, station))
        return self.music(station_id)

    async def _make_music(self, station_id, station):
        task = f"music:{station_id}"
        self.follow(task)
        old = self.music(station_id)
        try:
            rj = rj_of(station)
            tags = rj["music_style"] or MUSIC.get(rj["style"], MUSIC["classic"])
            self._music_state(station_id, {**old, "status": "making", "error": "",
                                           "tags": tags})
            stamp = uuid.uuid4().hex[:8]
            folder = f"music/{station_id}"
            (self.audio_dir / folder).mkdir(parents=True, exist_ok=True)
            beds, stings = [], []
            if self.library_bed(station):
                # From the bed library: the hosts' beds are picked link by link; here only
                # the stings of its jingles, the opening seconds of three of its tracks.
                tags = "from the bed library"
                for n in range(3):
                    track, _ = self.library_bed(station)
                    path = f"{folder}/sting-{stamp}-{n}.mp3"
                    await asyncio.to_thread(sting_from, self.ai.ffmpeg, track,
                                            self.audio_dir / path)
                    stings.append(path)
            else:
                pieces = await self.ai.music(tags, beds=1, stings=2)
                for n, data in enumerate(pieces):
                    kind = "bed" if n < 1 else "sting"
                    path = f"{folder}/{kind}-{stamp}-{n}.mp3"
                    pcm = await asyncio.to_thread(decode, self.ai.ffmpeg, data)
                    await asyncio.to_thread(encode, self.ai.ffmpeg, pcm, self.audio_dir / path,
                                            None, 1.0, False)
                    (beds if kind == "bed" else stings).append(path)
            # Jingles: the station's name shouted over each sting.
            voice_id = rj["ident_voice_id"] or rj["voice_id"]
            voice = (self.ai.voice(voice_id) if voice_id else None) or self.ai.default_voice()
            jingles = []
            words = {"frequency": spoken_frequency(station.get("frequency") or ""),
                     "name": station.get("name") or "the station"}
            for n, sting in enumerate(stings):
                line = IDENTS[n % len(IDENTS)].format(**words).replace("! !", "!")
                if not words["frequency"]:
                    line = f"{words['name']}!"
                pcm = await asyncio.to_thread(decode, self.ai.ffmpeg,
                                              await self.ai.speak(voice, line, rj["language"],
                                                                  "morning"))
                pcm = await asyncio.to_thread(trimmed, self.ai.ffmpeg, pcm)
                path = f"{folder}/jingle-{stamp}-{n}.mp3"
                await asyncio.to_thread(jingle, self.ai.ffmpeg, pcm,
                                        self.audio_dir / sting, self.audio_dir / path)
                jingles.append({"path": path, "text": line})
            # The jingles they replace are kept (the last 30), to hear again and put back.
            kept = (old.get("old_jingles") or []) + [
                {**j, "made": old.get("made")} for j in old.get("jingles", [])]
            self._music_state(station_id, {"status": "ready", "tags": tags, "beds": beds,
                                           "stings": stings, "jingles": jingles,
                                           "old_jingles": kept[-HISTORY_KEPT:],
                                           "made": self.clock(), "error": ""})
            for gone in old.get("beds", []) + old.get("stings", []) + [
                    j["path"] for j in kept[:-HISTORY_KEPT]]:
                self._drop_unused(gone)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            known = isinstance(error, HTTPException) and isinstance(error.detail, str)
            if not known:
                logger.exception("Could not make FM music for %s", station_id)
            self._music_state(station_id, {**old, "status": "failed" if not old.get("beds")
                                           else "ready", "error": error.detail if known
                                           else "The music couldn't be made."})
        finally:
            self.tasks.pop(task, None)

    def bed_library(self):
        """The bed library: {mood: [files]} of <audio>/beds/<mood>/."""
        root = self.audio_dir / "beds"
        if not root.is_dir():
            return {}
        return {d.name: files for d in sorted(root.iterdir()) if d.is_dir()
                and (files := sorted(f for f in d.iterdir()
                                     if f.suffix.lower() in (".mp3", ".flac", ".ogg", ".m4a",
                                                             ".opus", ".wav")))}

    def library_bed(self, station, choice=None):
        """A random stretch of a random track of the station's mood in the bed library:
        (file, where to start), or None if it uses generated music or there is none.
        `choice` (else the station's `bed_mood`): "" for the mood of its style, a mood, or
        "track:<mood>/<file>" for that one track."""
        rj = rj_of(station)
        chosen = rj["bed_mood"] if choice is None else choice
        mood = chosen or BED_MOODS.get(rj["style"], "upbeat")
        if mood == "generated":
            return None
        library = self.bed_library()
        if mood.startswith("track:"):
            of, _, name = mood[6:].partition("/")
            files = [f for f in library.get(of, []) if f.name == name]
        else:
            files = library.get(mood) or (not chosen and next(iter(library.values()), None))
        if not files:
            return None
        bed = self.rng.choice(files)
        length = self.lengths.get(bed)
        if length is None:
            length = self.lengths[bed] = duration_of(self.ai.ffmpeg, bed)
        # From somewhere in its middle, where a track is in full swing.
        at = self.rng.uniform(0.15, 0.55) * length if length > 90 else 0.0
        return bed, at

    def music_for(self, station, kind, station_id):
        """The bed, where in it to start, and jingle (or None) for a link of `kind`: (None,
        0, None) if the station has no music or doesn't want it under its hosts. The bed is
        from the bed library, else the music generated for the station. A station ID always
        opens with a jingle; other links now and then."""
        rj = rj_of(station)
        own = (rj["mix"].get(kind) or {}).get("music") or ""  # this kind of link's own
        if own == "none" or not (rj["music"] or own):
            return None, 0.0, None
        state = self.music(station_id) if station_id else {}
        picked = self.library_bed(station, own or None)
        if picked:
            bed, at = picked
        elif state.get("beds"):
            bed, at = self.audio_dir / self.rng.choice(state["beds"]), 0.0
        else:
            return None, 0.0, None
        jingles = state.get("jingles") or []
        sting = None
        if jingles and (kind == "station_id" or self.rng.random() < 0.3):
            sting = self.audio_dir / self.rng.choice(jingles)["path"]
        return bed, at, sting

    def ad_bed(self, station_id, station, choice=""):
        """The music under an ad: (file, where to start), or (None, 0). `choice`: the ad's
        own ("none", a mood of the bed library, "track:<mood>/<file>"), else as the
        station's hosts have it."""
        if choice == "none":
            return None, 0.0
        if choice:
            return self.library_bed(station or {}, choice) or (None, 0.0)
        bed, at, _ = self.music_for(station or {}, "ad", station_id)
        return bed, at

    async def make_jingle(self, station_id, station, text, voice_id="", music=""):
        """One more jingle for the station: `text` in a voice over the opening of a track
        (`music`: "" for the station's mood, a mood, "track:<mood>/<file>", or "none" for
        the voice alone). The station's other jingles stay."""
        rj = rj_of(station)
        voice_id = voice_id or rj["ident_voice_id"] or rj["voice_id"]
        voice = (self.ai.voice(voice_id) if voice_id else None) or self.ai.default_voice()
        if not voice:
            raise HTTPException(409, "Make a voice first.")
        picked = None if music == "none" else self.library_bed(station, music)
        if music != "none" and not picked:
            raise HTTPException(409, "There is no talk-over music to put under it: bring "
                                "some in on the Talk-over music page, or choose No music.")
        stamp = uuid.uuid4().hex[:8]
        folder = f"music/{station_id}"
        (self.audio_dir / folder).mkdir(parents=True, exist_ok=True)
        pcm = await asyncio.to_thread(
            decode, self.ai.ffmpeg, await self.ai.speak(voice, text, rj["language"], "morning"))
        pcm = await asyncio.to_thread(trimmed, self.ai.ffmpeg, pcm)
        path = f"{folder}/jingle-{stamp}-0.mp3"
        if picked:
            sting = self.audio_dir / f"{folder}/sting-{stamp}-0.mp3"
            await asyncio.to_thread(sting_from, self.ai.ffmpeg, picked[0], sting)
            await asyncio.to_thread(jingle, self.ai.ffmpeg, pcm, sting, self.audio_dir / path)
            sting.unlink(missing_ok=True)
        else:
            await asyncio.to_thread(encode, self.ai.ffmpeg, pcm, self.audio_dir / path)
        return self._add_jingle(station_id, {
            "path": path, "text": text, "voice": voice.get("name", ""),
            "music": "No music" if not picked else picked[0].stem, "made": self.clock()})

    async def upload_jingle(self, station_id, data, text=""):
        """A finished jingle, sent as a file: on air with the station's others."""
        stamp = uuid.uuid4().hex[:8]
        folder = f"music/{station_id}"
        (self.audio_dir / folder).mkdir(parents=True, exist_ok=True)
        path = f"{folder}/jingle-{stamp}-0.mp3"
        try:
            pcm = await asyncio.to_thread(decode, self.ai.ffmpeg, data)
        except Exception as error:
            raise HTTPException(422, "That file isn't audio this server can read.") from error
        if len(pcm) < SAMPLE_RATE:  # under half a second of sound
            raise HTTPException(422, "That file isn't audio this server can read.")
        await asyncio.to_thread(encode, self.ai.ffmpeg, pcm, self.audio_dir / path, None, 1.0,
                                False)
        return self._add_jingle(station_id, {"path": path, "text": text or "Uploaded jingle",
                                             "music": "Uploaded", "made": self.clock()})

    def _add_jingle(self, station_id, made):
        state = {k: v for k, v in self.music(station_id).items()
                 if k not in ("making", "progress")}
        state.setdefault("beds", [])
        state.setdefault("stings", [])
        state["jingles"] = [*(state.get("jingles") or []), made]
        state.update(status="ready", error="")
        state.setdefault("made", self.clock())
        self._music_state(station_id, state)
        return self.music(station_id)

    def delete_music(self, station_id):
        state = self.music(station_id)
        with self.catalogue.db() as db:
            db.execute("DELETE FROM fm_music WHERE station_id=?", (station_id,))
        for gone in state.get("beds", []) + state.get("stings", []) + [
                j["path"] for j in state.get("jingles", []) + state.get("old_jingles", [])]:
            self._drop_unused(gone)

    def music_file(self, station_id, name):
        state = self.music(station_id)
        files = state.get("beds", []) + state.get("stings", []) + [
            j["path"] for j in state.get("jingles", []) + state.get("old_jingles", [])]
        match = next((f for f in files if f.rsplit("/", 1)[-1] == name), None)
        if not match or not (self.audio_dir / match).is_file():
            raise HTTPException(404, "No such music")
        return self.audio_dir / match

    # ------------------------------------------------------------------ serving

    async def audio(self, item_id):
        """The MP3 of a break, waiting a little for a link still being made; silence of its
        length if it isn't ready in time. None if there is no such break."""
        with self.catalogue.db() as db:
            row = db.execute("SELECT * FROM fm_breaks WHERE lower(id)=?",
                             (key(item_id),)).fetchone()
        if not row:
            return None
        if row["status"] in ("planned", "making") and row["id"] in self.tasks:
            try:
                await asyncio.wait_for(asyncio.shield(self.tasks[row["id"]]), WAIT_SECONDS)
            except (asyncio.TimeoutError, Exception):
                pass
            with self.catalogue.db() as db:
                row = db.execute("SELECT * FROM fm_breaks WHERE id=?", (row["id"],)).fetchone()
            if not row:
                return None
        if row["status"] == "ready" and row["path"] and (self.audio_dir / row["path"]).is_file():
            return self.audio_dir / row["path"]
        # Not ready: the station's own music for the slot (a jingle, then its bed), never
        # dead air; silence only for a station without music.
        station = self.station_of(row["station_id"]) or {}
        bed, bed_at, _ = self.music_for({**station, "rj": {**(station.get("rj") or {}),
                                                            "music": True}},
                                        "link", row["station_id"])
        if bed:
            jingles = self.music(row["station_id"]).get("jingles") or []
            sting = self.audio_dir / jingles[0]["path"] if jingles else None
            path = self.audio_dir / "filler" / f"{row['id']}.mp3"
            if path.is_file():
                return path
            try:
                await asyncio.to_thread(produce, self.ai.ffmpeg, b"\0\0" * 4410, path,
                                        row["seconds"], 1.0, bed, sting, bed_at)
                return path
            except HTTPException as error:
                logger.warning("FM filler music couldn't be made: %s", error.detail)
        path = self.audio_dir / "silence" / f"{round(row['seconds'] * 1000)}.mp3"
        if not path.is_file():
            from .rj import silence
            await asyncio.to_thread(silence, self.ai.ffmpeg, path, row["seconds"])
        return path

    def item(self, row_or_id, station):
        """A break as the apps see it: an Audio item."""
        with self.catalogue.db() as db:
            row = db.execute("SELECT * FROM fm_breaks WHERE id=?", (row_or_id,)).fetchone()
        data = json.loads(row["data"]) if row else {}
        rj = rj_of(station)
        where = " ".join(filter(None, [station.get("frequency"), station.get("name")]))
        if row and row["kind"] == "song":  # a song carried on after the hosts talked over it
            about = data.get("about") or {}
            return {"Id": row_or_id, "Name": about.get("Name") or "On air", "Type": "Audio",
                    "MediaType": "Audio", "Artists": about.get("Artists") or [],
                    "AlbumArtist": about.get("AlbumArtist") or "",
                    "Album": about.get("Album") or "", "AlbumId": about.get("AlbumId"),
                    "AlbumPrimaryImageTag": about.get("AlbumPrimaryImageTag"),
                    "RunTimeTicks": int(row["seconds"] * 10_000_000), "IsFolder": False,
                    "Container": "mp3", "ImageTags": {},
                    "NormalizationGain": data.get("gain"),
                    "MeduFm": {"break": "song", "kind": "", "text": "",
                               "item": data.get("item")}}
        if row and row["kind"] == "ad" and data.get("spot") == "jingle":
            name, artist = where or "Jingle", "MĒDU Radio"
        elif row and row["kind"] == "ad" and data.get("spot") == "news":
            name, artist = data.get("name") or "News", f"News · {where}"
        elif row and row["kind"] == "ad":
            name, artist = data.get("name") or "Advertisement", f"Ad break · {where}"
        else:
            name = rj["name"] or "On air"
            artist = where
        return {"Id": row_or_id, "Name": name, "Type": "Audio", "MediaType": "Audio",
                "Artists": [artist], "AlbumArtist": where, "Album": "MĒDU Radio",
                "RunTimeTicks": int((row["seconds"] if row else 0) * 10_000_000),
                "IsFolder": False, "Container": "mp3", "ImageTags": {},
                "NormalizationGain": data.get("gain"),  # of the song the hosts talk over
                "MeduFm": {"break": row["kind"] if row else "link",
                           "kind": data.get("kind", "") if row else "",
                           "text": row["text"] if row else ""}}

    def describe(self, station_id, now):
        """The station's breaks coming up, for the dashboard."""
        with self.catalogue.db() as db:
            rows = db.execute("SELECT * FROM fm_breaks WHERE station_id=? AND start+seconds>? "
                              "ORDER BY start", (station_id, now)).fetchall()
        return [{"id": r["id"], "kind": r["kind"], "start": int(r["start"] * 1000),
                 "seconds": r["seconds"], "status": r["status"], "text": r["text"],
                 "error": r["error"], "link": json.loads(r["data"]).get("kind", ""),
                 "progress": self.progress(r["id"])}
                for r in rows]

    # ------------------------------------------------------------------ ads
    # Each station has its own ads, written in its style. An ad is one of: "ai" (a prompt
    # says what it is and how it sounds; with `web`, the web is searched first, for its
    # `keywords` in turn, and a new take is made every `every_hours` from the latest that is
    # found, the newest `keep` takes staying in rotation: ads, or news when `spot` is
    # "news"), "script" (spoken as written), "audio" (a file) or "search" (older).

    def _ads(self, db=None, station_id=None):
        if db is None:
            with self.catalogue.db() as db:
                return self._ads(db, station_id)
        rows = db.execute("SELECT * FROM fm_ads ORDER BY created").fetchall()
        ads = [{"id": r["id"], "station_id": r["station_id"], "data": json.loads(r["data"]),
                "state": json.loads(r["state"]), "created": r["created"],
                "updated": r["updated"]} for r in rows]
        return ads if station_id is None else [a for a in ads if a["station_id"] == station_id]

    def _ad(self, ad_id, station_id=None):
        found = next((a for a in self._ads() if a["id"] == ad_id
                      and (station_id is None or a["station_id"] == station_id)), None)
        if not found:
            raise HTTPException(404, "No such ad")
        return found

    def ad_out(self, ad):
        state, data = ad["state"], ad["data"]
        takes = takes_of(state)
        due = None
        every = every_hours(data)
        if every and takes:
            due = int((max(t["made"] for t in takes) + every * 3600) * 1000)
        newest = takes[-1] if takes else {}
        return {"id": ad["id"], "station_id": ad["station_id"], **data,
                "every_hours": every,
                "status": "ready" if takes else state.get("status", "new"),
                "script": newest.get("text", ""), "sources": newest.get("sources", []),
                "length": newest.get("seconds"), "error": state.get("error", ""),
                "made": int(newest["made"] * 1000) if newest.get("made") else None,
                "takes": [{"made": int(t["made"] * 1000), "seconds": t["seconds"],
                           "text": t.get("text", ""), "sources": t.get("sources", []),
                           "keyword": t.get("keyword", "")} for t in reversed(takes)],
                # Takes no longer on air, kept to hear again and put back: newest first.
                "history": [{"made": int(t["made"] * 1000), "seconds": t["seconds"],
                             "text": t.get("text", ""), "keyword": t.get("keyword", "")}
                            for t in reversed(state.get("history") or [])],
                "next_refresh": due, "making": ad["id"] in self.tasks,
                "progress": self.progress(ad["id"])}

    def ads(self, station_id=""):
        self.refresh_ads()
        return [self.ad_out(a) for a in self._ads(station_id=station_id)]

    def check_ad(self, data):
        if data["kind"] == "script" and not data.get("text"):
            raise HTTPException(422, "Write what the ad says.")
        if data["kind"] == "search" and not data.get("query"):
            raise HTTPException(422, "Give what to search the web for.")
        if data["kind"] == "ai" and not data.get("prompt"):
            raise HTTPException(422, "Say what the ad is and how it should sound.")
        searching = self.ai.settings()["search"]["provider"]
        if data["kind"] == "ai" and data.get("web") and not searching:
            raise HTTPException(409, "Set up web search first (Settings → AI connections).")

    def create_ad(self, data, station_id="", station=None):
        self.check_ad(data)
        ad_id = uuid.uuid4().hex
        stamp = self.clock()
        with self.catalogue.db() as db:
            db.execute("INSERT INTO fm_ads (id, data, state, created, updated, station_id) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (ad_id, json.dumps(data),
                                                     json.dumps({"status": "new"}), stamp,
                                                     stamp, station_id))
        if data["kind"] != "audio":
            self.make_ad(ad_id, station)
        return self.ad_out(self._ad(ad_id))

    def update_ad(self, ad_id, data, station_id=None, station=None):
        old = self._ad(ad_id, station_id)
        self.check_ad(data)
        data["upload"] = old["data"].get("upload")
        with self.catalogue.db() as db:
            db.execute("UPDATE fm_ads SET data=?, updated=? WHERE id=?",
                       (json.dumps(data), self.clock(), ad_id))
        if version_of(data) != old["state"].get("version") and data["kind"] != "audio":
            self.make_ad(ad_id, station, fresh=True)
        return self.ad_out(self._ad(ad_id))

    def delete_ad(self, ad_id, station_id=None):
        ad = self._ad(ad_id, station_id)
        task = self.tasks.pop(ad_id, None)
        if task:
            task.cancel()
        with self.catalogue.db() as db:
            db.execute("DELETE FROM fm_ads WHERE id=?", (ad_id,))
        # Its audio stays until breaks already planned with it have aired.
        return ad

    def delete_station_ads(self, station_id):
        for ad in self._ads(station_id=station_id):
            self.delete_ad(ad["id"])
        self.delete_music(station_id)

    def _ad_state(self, ad_id, state):
        with self.catalogue.db() as db:
            db.execute("UPDATE fm_ads SET state=? WHERE id=?", (json.dumps(state), ad_id))

    def make_ad(self, ad_id, station=None, fresh=False):
        """Make a new take of the ad, in the background (`fresh`: its old takes go, as its
        settings changed)."""
        if ad_id in self.tasks:
            return
        self.tasks[ad_id] = asyncio.create_task(self._make_ad(ad_id, station, fresh))

    async def _make_ad(self, ad_id, station, fresh):
        self.follow(ad_id)
        try:
            ad = self._ad(ad_id)
            data, state = ad["data"], ad["state"]
            station = station or self.station_of(ad["station_id"]) or {}
            ads = ads_of(station)
            rj = rj_of(station)
            voice_id = data.get("voice_id") or ads["voice_id"] or rj["voice_id"]
            voice = (self.ai.voice(voice_id) if voice_id else None) or self.ai.default_voice()
            if not voice:
                raise HTTPException(409, "Make a voice for the ads first.")
            keyword = ""
            if data["kind"] == "ai" and data.get("web") and data.get("keywords"):
                turn = state.get("turn", 0)
                keyword = data["keywords"][turn % len(data["keywords"])]
                state["turn"] = turn + 1
            text, sources = await self.ai.write_ad({**data, "query": keyword or data.get(
                "query", "")}, station)
            if refusal(text):
                raise HTTPException(502, "Nothing usable was found to make this from; the "
                                    "last one stays on air.")
            if data["kind"] != "script" and len(text.split()) < words_for(data["seconds"]) * 0.6:
                # Much shorter than asked: filled out, facts unchanged.
                longer = await self.ai.chat(
                    "Lengthen this radio spot to about the given number of words: more "
                    "colour, reaction and personality, the same facts and nothing invented. "
                    "Spoken words only, punctuated for a speech engine.",
                    f"About {words_for(data['seconds'])} words:\n{text}")
                if not refusal(longer) and len(longer.split()) > len(text.split()):
                    text = longer
            name = f"ads/{ad_id}-{uuid.uuid4().hex[:10]}.mp3"
            language = data.get("language") or rj["language"] or "English"
            style = "ad" if data.get("spot") != "news" else rj["style"]
            bed, bed_at = self.ad_bed(ad["station_id"], station, data.get("music") or "")
            under = (data.get("music_level") or 0) / 100 or None
            said, _ = await self.ai.render(voice, text, self.audio_dir / name, None,
                                           language, style, bed, bed_at=bed_at, bed_under=under)
            if said > data["seconds"] * 1.3:  # far too long: once more, shorter
                text = await self.ai.chat(
                    "Shorten this radio spot to about the given number of words, keeping "
                    "what it is about and its ending. Spoken words only.",
                    f"About {words_for(data['seconds'] * 0.9)} words:\n{text}")
                said, _ = await self.ai.render(voice, text, self.audio_dir / name, None,
                                               language, style, bed, bed_at=bed_at, bed_under=under)
            self._ad_made(ad_id, state, {"path": name, "seconds": round(said, 3),
                                         "text": text, "sources": sources,
                                         "keyword": keyword, "made": self.clock()},
                          version_of(data), fresh)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            known = isinstance(error, HTTPException) and isinstance(error.detail, str)
            if not known:
                logger.exception("Could not make FM ad %s", ad_id)
            try:
                state = self._ad(ad_id)["state"]
            except HTTPException:
                return
            # An ad that has takes stays on air with them.
            state.update(error=error.detail if known else "The ad couldn't be made.",
                         tried=self.clock())
            if not takes_of(state):
                state["status"] = "failed"
            self._ad_state(ad_id, state)
        finally:
            self.tasks.pop(ad_id, None)

    def station_of(self, station_id):
        """A station's settings (for an ad made without them at hand)."""
        if not station_id:
            return None
        with self.catalogue.db() as db:
            row = db.execute("SELECT data FROM fm_stations WHERE id=?",
                             (station_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _ad_made(self, ad_id, state, take, version, fresh=False):
        try:
            ad = self._ad(ad_id)
        except HTTPException:
            (self.audio_dir / take["path"]).unlink(missing_ok=True)
            return
        keep = max(1, int(ad["data"].get("keep") or 1))
        old = [] if fresh else takes_of(state)
        dropped = takes_of(state) if fresh else []
        takes = old + [take]
        dropped += takes[:-keep]
        takes = takes[-keep:]
        # Takes that leave the rotation are kept (the last 30), to hear again and put back.
        history = (state.get("history") or []) + sorted(dropped, key=lambda t: t["made"])
        gone, history = history[:-HISTORY_KEPT], history[-HISTORY_KEPT:]
        state.pop("path", None)
        state.pop("seconds", None)
        state.update(status="ready", takes=takes, history=history, version=version, error="")
        self._ad_state(ad_id, state)
        for old_take in gone:
            self._drop_unused(old_take["path"])

    def ad_take(self, ad_id, station_id, action, made, old):
        """Choose between an ad's takes. `made` (ms) says which; `old`: it is one of the
        kept ones, not on air. "use": a kept take goes back on air as the ad's newest (the
        oldest on air makes room for it). "retire": a take on air is kept instead (not the
        last one). "delete": a kept take is deleted for good."""
        ad = self._ad(ad_id, station_id)
        state = ad["state"]
        takes, history = takes_of(state), list(state.get("history") or [])
        pool = history if old else takes
        take = next((t for t in pool if int(t["made"] * 1000) == made), None)
        if not take:
            raise HTTPException(404, "That take is gone.")
        if action == "use" and old:
            keep = max(1, int(ad["data"].get("keep") or 1))
            history.remove(take)
            takes.append(take)
            history += takes[:-keep]
            takes = takes[-keep:]
        elif action == "retire" and not old:
            if len(takes) < 2:
                raise HTTPException(409, "It is the ad's only take on air.")
            takes.remove(take)
            history.append(take)
        elif action == "delete" and old:
            history.remove(take)
            self._drop_unused(take["path"])
        else:
            raise HTTPException(422, "That can't be done with this take.")
        history.sort(key=lambda t: t["made"])
        for gone in history[:-HISTORY_KEPT]:
            self._drop_unused(gone["path"])
        state.pop("path", None)
        state.pop("seconds", None)
        state.update(takes=takes, history=history[-HISTORY_KEPT:])
        self._ad_state(ad_id, state)
        return self.ad_out(self._ad(ad_id, station_id))

    def jingle_take(self, station_id, action, name):
        """Choose between a station's jingles, as `ad_take`: "use" puts a kept jingle
        (`name`: its file) back on air, "retire" keeps one that is on air instead,
        "delete" deletes a kept one."""
        state = self.music(station_id)
        state.pop("making", None)
        state.pop("progress", None)
        jingles, kept = list(state.get("jingles") or []), list(state.get("old_jingles") or [])
        pool = kept if action in ("use", "delete") else jingles
        pick = next((j for j in pool if j["path"].rsplit("/", 1)[-1] == name), None)
        if not pick:
            raise HTTPException(404, "That jingle is gone.")
        if action == "use":
            kept.remove(pick)
            jingles.append(pick)
        elif action == "retire":
            jingles.remove(pick)
            kept.append(pick)
        elif action == "delete":
            kept.remove(pick)
            self._drop_unused(pick["path"])
        else:
            raise HTTPException(422, "Unknown action")
        for gone in kept[:-HISTORY_KEPT]:
            self._drop_unused(gone["path"])
        self._music_state(station_id, {**state, "jingles": jingles,
                                       "old_jingles": kept[-HISTORY_KEPT:]})
        return self.music(station_id)

    def _drop_unused(self, path):
        with self.catalogue.db() as db:
            used = db.execute("SELECT 1 FROM fm_breaks WHERE path=?", (path,)).fetchone()
        if not used:
            (self.audio_dir / path).unlink(missing_ok=True)

    async def upload_ad(self, ad_id, data, station_id=None):
        """An ad's own audio file."""
        ad = self._ad(ad_id, station_id)
        if ad["data"]["kind"] != "audio":
            raise HTTPException(422, "Only an uploaded ad takes an audio file.")
        from .rj import decode, encode, length_of
        pcm = await asyncio.to_thread(decode, self.ai.ffmpeg, data)
        said = length_of(pcm)
        if not AD_SECONDS[0] / 4 <= said <= 120:
            raise HTTPException(422, "An ad is between 3 seconds and 2 minutes long.")
        version = hashlib.sha256(data).hexdigest()[:12]
        name = f"ads/{ad_id}-{version}.mp3"
        await asyncio.to_thread(encode, self.ai.ffmpeg, pcm, self.audio_dir / name)
        ad["data"]["upload"] = version
        with self.catalogue.db() as db:
            db.execute("UPDATE fm_ads SET data=? WHERE id=?", (json.dumps(ad["data"]), ad_id))
        self._ad_made(ad_id, ad["state"], {"path": name, "seconds": round(said, 3),
                                           "text": "", "sources": [], "made": self.clock()},
                      version_of(ad["data"]), fresh=True)
        return self.ad_out(self._ad(ad_id))

    def ad_audio(self, ad_id, station_id=None, take=0, old=False):
        state = self._ad(ad_id, station_id)["state"]
        takes = (state.get("history") or []) if old else takes_of(state)
        if not takes or not 0 <= take < len(takes):
            raise HTTPException(404, "That ad has no audio yet")
        path = self.audio_dir / list(reversed(takes))[take]["path"]
        if not path.is_file():
            raise HTTPException(404, "That ad has no audio yet")
        return path

    def refresh_ads(self):
        """Ads due a new take (made from the web every few hours, or a search ad due to be
        searched again), and ads whose making was cut off, are made, in the background."""
        now = self.clock()
        for ad in self._ads():
            if ad["id"] in self.tasks:
                continue
            takes = takes_of(ad["state"])
            if (not takes and ad["data"]["kind"] != "audio"
                    and ad["state"].get("status") == "new"):
                self.make_ad(ad["id"])  # its making was cut off (the server restarted)
                continue
            every = every_hours(ad["data"])
            if not every:
                continue
            last = max([t["made"] for t in takes] + [ad["state"].get("tried") or 0])
            if last and last + every * 3600 <= now:
                self.make_ad(ad["id"])

    async def settle(self):
        await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
