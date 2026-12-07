"""MĒDU FM's bed library: the music a station's hosts and ads talk over.

Tracks live in `<fm_audio>/beds/<mood>/` as MP3s. They are brought in from the Jellyfin
library (playlists, albums, artists, genres, songs, or a whole library), uploaded, or copied
there by hand. Only use music you may broadcast under talk: royalty-free or your own.
"""

import asyncio
import logging
import random
import re
import subprocess
import uuid

from fastapi import HTTPException

from .jellyfin import valid_id

log = logging.getLogger("medu.fm")
MOOD = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
RESERVED = {"generated"}
AUDIO = (".mp3", ".flac", ".ogg", ".m4a", ".opus", ".wav")
MOST = 300  # tracks in one import


def safe_name(artist, title):
    name = re.sub(r"[^\w \-\(\)!,']", "", " - ".join(filter(None, [artist, title]))).strip()
    return (name[:120] or uuid.uuid4().hex[:12]) + ".mp3"


def mood_of(mood):
    mood = (mood or "").strip().lower().replace(" ", "-")
    if not MOOD.fullmatch(mood) or mood in RESERVED:
        raise HTTPException(422, "A mood's name is up to 24 letters, digits, - or _.")
    return mood


class Beds:
    def __init__(self, breaks, jellyfin, fm):
        self.breaks, self.jellyfin, self.fm = breaks, jellyfin, fm
        self.root = breaks.audio_dir / "beds"
        self.job = None  # the import under way, or the last one
        self.task = None

    @property
    def ffmpeg(self):
        return self.breaks.ai.ffmpeg

    def folder(self, mood):
        return self.root / mood_of(mood)

    def file(self, mood, name):
        path = self.folder(mood) / name
        if "/" in name or "\\" in name or name.startswith(".") or not path.is_file():
            raise HTTPException(404, "No such track")
        return path

    def length(self, path):
        from .breaks import duration_of
        lengths = self.breaks.lengths
        if path not in lengths:
            lengths[path] = duration_of(self.ffmpeg, path)
        return lengths[path]

    async def listing(self):
        """{folder, moods: {mood: [{name, seconds}]}, job}."""
        library = self.breaks.bed_library()
        if self.root.is_dir():  # an empty mood is still a mood
            for d in sorted(self.root.iterdir()):
                if d.is_dir() and MOOD.fullmatch(d.name):
                    library.setdefault(d.name, [])
        moods = {}
        for mood, files in sorted(library.items()):
            lengths = await asyncio.to_thread(lambda fs=files: [self.length(f) for f in fs])
            moods[mood] = [{"name": f.name, "seconds": round(s, 1)}
                           for f, s in zip(files, lengths)]
        return {"folder": str(self.root), "moods": moods, "job": self.job}

    def convert(self, source, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_suffix(".part")
        run = subprocess.run([self.ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(source),
                              "-vn", "-map_metadata", "-1", "-ar", "44100", "-ac", "2",
                              "-b:a", "192k", "-f", "mp3", str(part)],
                             capture_output=True, timeout=600)
        if run.returncode or not part.exists() or part.stat().st_size < 1000:
            part.unlink(missing_ok=True)
            raise HTTPException(422, "That file isn't audio FFmpeg can read.")
        part.replace(target)

    async def upload(self, mood, name, data):
        folder = self.folder(mood)
        stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", name or "")
        target = folder / safe_name("", stem)
        folder.mkdir(parents=True, exist_ok=True)
        temp = folder / f".upload-{uuid.uuid4().hex}"
        temp.write_bytes(data)
        try:
            await asyncio.to_thread(self.convert, temp, target)
        finally:
            temp.unlink(missing_ok=True)
        return await self.listing()

    def delete(self, mood, name=None):
        """A track, or (without `name`) a whole mood."""
        if name is not None:
            path = self.file(mood, name)
            path.unlink()
            self.breaks.lengths.pop(path, None)
            return
        folder = self.folder(mood)
        if folder.is_dir():
            for f in folder.iterdir():
                if f.is_file():
                    f.unlink()
                    self.breaks.lengths.pop(f, None)
            folder.rmdir()

    def move(self, mood, name, to):
        path, target = self.file(mood, name), self.folder(to)
        target.mkdir(parents=True, exist_ok=True)
        path.replace(target / name)
        self.breaks.lengths.pop(path, None)

    # ------------------------------------------------------------------ from Jellyfin

    async def songs(self, identity, kind, ids, limit):
        """The songs of what was picked: playlists, albums, artists, genres, songs, or
        whole libraries (`kind` "library"), at most `limit`, a random lot if there are more."""
        if kind == "library":
            items = []
            for library in ids:
                page = await self.jellyfin.items(identity, ParentId=valid_id(library),
                                                 SortBy="Random", Limit=limit)
                items += page.get("Items", [])
        else:
            _, items = await self.fm._listed(identity, {"type": kind, "ids": ids}, None)
        seen, out = set(), []
        for item in items:
            if item.get("Id") and item["Id"] not in seen and item.get("Type", "Audio") == "Audio":
                seen.add(item["Id"])
                out.append(item)
        if len(out) > limit:
            out = random.sample(out, limit)
        return out

    async def bring(self, identity, mood, kind, ids, limit=100):
        """Start bringing music in from Jellyfin, in the background. `job` in the listing
        shows how far it is."""
        if self.task and not self.task.done():
            raise HTTPException(409, "Music is already being brought in: wait for it.")
        mood = mood_of(mood)
        items = await self.songs(identity, kind, ids, max(1, min(MOST, limit)))
        if not items:
            raise HTTPException(404, "No songs were found there.")
        self.job = {"mood": mood, "total": len(items), "done": 0, "added": 0, "skipped": 0,
                    "failed": 0, "running": True, "error": ""}
        self.task = asyncio.create_task(self._bring(identity, mood, items))
        return self.job

    async def _bring(self, identity, mood, items):
        job, folder = self.job, self.folder(mood)
        folder.mkdir(parents=True, exist_ok=True)
        try:
            for item in items:
                target = folder / safe_name(", ".join(item.get("Artists") or [])
                                            or item.get("AlbumArtist") or "",
                                            item.get("Name") or "")
                if target.exists():
                    job["skipped"] += 1
                else:
                    temp = folder / f".fetch-{uuid.uuid4().hex}"
                    try:
                        async with self.jellyfin.client.stream(
                                "GET", f"{self.jellyfin.settings.jellyfin_url}/Audio/"
                                f"{valid_id(item['Id'])}/stream", params={"static": "true"},
                                headers=identity.headers, timeout=300) as response:
                            response.raise_for_status()
                            with temp.open("wb") as out:
                                async for chunk in response.aiter_bytes():
                                    out.write(chunk)
                        await asyncio.to_thread(self.convert, temp, target)
                        job["added"] += 1
                    except Exception as error:  # one bad track doesn't stop the rest
                        log.warning("bed import: %s: %s", item.get("Name"), error)
                        job["failed"] += 1
                    finally:
                        temp.unlink(missing_ok=True)
                job["done"] += 1
        except asyncio.CancelledError:
            job["error"] = "Stopped"
            raise
        finally:
            job["running"] = False

    def stop(self):
        if self.task and not self.task.done():
            self.task.cancel()

    async def close(self):
        self.stop()
        if self.task:
            await asyncio.gather(self.task, return_exceptions=True)
