import asyncio
import time
import uuid
from collections import deque

from fastapi import HTTPException

from .audiomuse import ProviderUnavailable
from .jellyfin import key, valid_id


def normalized(value):
    return " ".join(str(value).casefold().split())


def diversify(items, limit, excluded=(), banned=(), reference_items=()):
    excluded = {key(i) for i in excluded} | {key(i) for i in banned}
    seen, recordings, recent_artists = set(), set(), deque(maxlen=3)
    excluded_recordings = set()
    for item in list(items) + list(reference_items):
        if key(item.get("Id", "")) in excluded:
            artist = normalized(" / ".join(item.get("Artists") or [item.get("AlbumArtist", "")]))
            recording = item.get("ProviderIds", {}).get("MusicBrainzTrack")
            excluded_recordings.add(recording or (normalized(item.get("Name", "")), artist))
    selected, deferred = [], []
    for item in items:
        item_id = key(item.get("Id", ""))
        if not item_id or item_id in excluded or item_id in seen:
            continue
        seen.add(item_id)
        artist = normalized(" / ".join(item.get("Artists") or [item.get("AlbumArtist", "")]))
        recording = item.get("ProviderIds", {}).get("MusicBrainzTrack")
        recording = recording or (normalized(item.get("Name", "")), artist)
        if recording in recordings or recording in excluded_recordings:
            continue
        recordings.add(recording)
        if artist and artist in recent_artists:
            deferred.append(item)
            continue
        selected.append(item)
        recent_artists.append(artist)
    # Small libraries may need to relax artist spacing, never access or dislike constraints.
    return (selected + deferred)[:limit]


class Recommendations:
    def __init__(self, jellyfin, provider, acoustic, experience, taste=None):
        self.jellyfin, self.provider = jellyfin, provider
        self.acoustic, self.experience = acoustic, experience
        self.taste = taste
        self.radio_locks = {}

    def result(self, identity, items, source, reason):
        request_id = str(uuid.uuid4())
        self.experience.expose(identity.user_id, [i["Id"] for i in items], request_id)
        return {"request_id": request_id, "source": source, "reason": reason,
                "items": items, "count": len(items)}

    async def similar(self, identity, seed_id, limit=50, library_id=None, exclude=(),
                      record_exposure=True):
        seed = await self.jellyfin.item(identity, seed_id)
        seed_id = seed["Id"]
        if seed.get("Type") not in {None, "Audio"}:
            params = {"Limit": 5}
            if seed.get("Type") == "MusicArtist":
                params["ArtistIds"] = seed_id
            else:
                params["ParentId"] = seed_id
            tracks = (await self.jellyfin.items(identity, **params)).get("Items", [])
            if not tracks:
                return self.result(identity, [], "jellyfin", "no_visible_seed_tracks")
            seed_id = tracks[0]["Id"]
        if library_id:
            valid_id(library_id)
            if not await self.jellyfin.hydrate(identity, [seed_id], library_id):
                raise HTTPException(404, "Seed track is not visible in the selected library")
        pool_size = min(1000, max(100, limit * 10))
        ids, source = [], "jellyfin"
        try:
            ids = await self.provider.similar(seed_id, pool_size)
            if ids:
                source = "audiomuse"
        except ProviderUnavailable:
            pass
        if not ids:
            ids = await self.acoustic.similar(seed_id, pool_size)
            if ids:
                source = "local_acoustic"
        items = await self.jellyfin.hydrate(identity, ids, library_id) if ids else []
        if not items:
            native = await self.jellyfin.native_mix(identity, seed_id, pool_size)
            items = await self.jellyfin.hydrate(identity, [i["Id"] for i in native], library_id)
            source = "jellyfin"
        feedback, _, _ = self.experience.signals(identity.user_id)
        banned = [i for i, rating in feedback.items() if rating == "dislike"]
        items = diversify(items, limit, excluded=[seed_id, *exclude], banned=banned,
                          reference_items=[seed])
        reason = "similar_audio" if source != "jellyfin" else "genre_fallback"
        if not record_exposure:
            return {"items": items, "count": len(items), "source": source, "reason": reason}
        return self.result(identity, items, source, reason)

    # A CLAP match below this share of the best score is a different sound, not a weaker
    # version of it (measured on a 7k-song library: good matches fall off gradually).
    VIBE_KEEP_RATIO = 0.75
    VIBE_MIN_RESULTS = 10
    VIBE_WEAK_SCORE = 0.3      # the best match itself barely fits the words
    LIKED_BONUS, ARTIST_BONUS = 0.012, 0.006   # enough to reorder near-ties only
    OPTIONS_TTL = 10 * 60

    async def vibe(self, identity, query, limit=50, library_id=None, steering=()):
        try:
            pairs = await self.provider.vibe(query, min(1000, max(100, limit * 10)), steering)
        except ProviderUnavailable:
            if not self.provider.configured:
                raise HTTPException(503, "Vibe search needs AudioMuse to be set up") from None
            raise HTTPException(
                503, "Vibe search isn't ready yet: AudioMuse is still building its sound index. "
                "It starts working once the first albums are analysed.",
            ) from None
        score = {key(i): s for i, s in pairs}
        items = await self.jellyfin.hydrate(identity, [i for i, _ in pairs], library_id)
        known = [score[key(i["Id"])] for i in items if score.get(key(i["Id"])) is not None]
        best = max(known, default=None)
        if best is not None:
            floor = best * self.VIBE_KEEP_RATIO
            strong = [i for i in items if (score.get(key(i["Id"])) or 0) >= floor]
            rest = [i for i in items if (score.get(key(i["Id"])) or 0) < floor]
            items = strong + rest[:max(0, min(limit, self.VIBE_MIN_RESULTS) - len(strong))]
        feedback, _, _ = self.experience.signals(identity.user_id)
        liked = {key(i) for i, r in feedback.items() if r == "like"}
        profile = self.taste.cached(identity.user_id, library_id) if self.taste else None
        artists = {key(a) for a in (profile or {}).get("artists", [])}

        def ranked(pair):
            position, item = pair
            value = score.get(key(item["Id"]))
            if value is None:
                return (1, position)
            if key(item["Id"]) in liked or (item.get("UserData") or {}).get("IsFavorite"):
                value += self.LIKED_BONUS
            if any(key(a.get("Id", "")) in artists for a in item.get("ArtistItems") or []):
                value += self.ARTIST_BONUS
            return (0, -value)

        items = [item for _, item in sorted(enumerate(items), key=ranked)]
        items = diversify(items, limit, banned=[i for i, r in feedback.items() if r == "dislike"])
        result = self.result(identity, items, "audiomuse", "text_audio_similarity")
        result["weak_match"] = best is not None and best < self.VIBE_WEAK_SCORE
        if steering:
            result["steering"] = [dict(t) for t in steering]
        return result

    async def vibe_options(self):
        """Steering concepts and suggested queries; library-level, the same for every user."""
        cached = getattr(self, "_options", None)
        if cached and time.monotonic() - cached[0] < self.OPTIONS_TTL:
            return cached[1]
        options = {"available": False, "concepts": None, "suggestions": []}
        if self.provider.configured:
            for name, read in (("concepts", self.provider.concepts),
                               ("suggestions", self.provider.suggestions)):
                try:
                    options[name] = await read()
                    options["available"] = True
                except ProviderUnavailable:
                    pass
        if options["available"]:
            self._options = (time.monotonic(), options)
        return options

    async def taste_pills(self, identity, library_id=None, refresh=False):
        profile = await self.taste.profile(identity, library_id, refresh)
        options = await self.vibe_options() if profile["pills"] else {}
        concepts = {}
        for group in (options.get("concepts") or {}).get("categories", []):
            for term in group["terms"]:
                concepts.setdefault(term.casefold(), term)
        pills = []
        for pill in profile["pills"]:
            words = [t.casefold() for t in pill.get("terms", [])]
            pill = {k: v for k, v in pill.items() if k != "terms"}
            if pill["kind"] == "vibe":
                # Steer towards the words a pill is made of when AudioMuse knows them.
                terms = [concepts.get(t) or concepts.get(f"{t} music") for t in words]
                steer = [{"term": t, "direction": "more", "weight": 3}
                         for t in dict.fromkeys(t for t in terms if t)]
                if steer:
                    pill["steering"] = steer
            pills.append(pill)
        return {"pills": pills, "source": profile["source"], "reason": profile["reason"],
                "songs": profile["songs"]}

    async def home(self, identity, limit=30, library_id=None):
        feedback, recent, exposed = self.experience.signals(identity.user_id)
        favorites = await self.jellyfin.items(
            identity, Filters="IsFavorite", SortBy="DatePlayed", SortOrder="Descending", Limit=10,
            **({"ParentId": library_id} if library_id else {}),
        )
        seeds = [i for i, rating in feedback.items() if rating == "like"] + recent
        seeds += [i["Id"] for i in favorites.get("Items", [])]
        seeds = list(dict.fromkeys(seeds))[:3]
        candidates, sources = [], []
        for seed in seeds:
            try:
                result = await self.similar(
                    identity, seed, max(limit, 20), library_id, record_exposure=False
                )
                candidates.append(result["items"])
                sources.append(result["source"])
            except HTTPException as exc:
                if exc.status_code not in {403, 404}:
                    raise
        # Round-robin multiple taste seeds instead of averaging incompatible styles.
        merged = []
        for offset in range(max((len(c) for c in candidates), default=0)):
            merged.extend(c[offset] for c in candidates if offset < len(c))
        random = await self.jellyfin.items(
            identity, SortBy="Random", Limit=max(50, limit * 2),
            **({"ParentId": library_id} if library_id else {}),
        )
        # Hydrate all candidates again; response fields always come from the user's view.
        ids = [i["Id"] for i in merged + random.get("Items", [])]
        visible = await self.jellyfin.hydrate(identity, ids, library_id)
        banned = [i for i, rating in feedback.items() if rating == "dislike"]
        fresh = [i for i in visible if i["Id"] not in exposed]
        repeats = [i for i in visible if i["Id"] in exposed]
        items = diversify(fresh + repeats, limit, banned=banned)
        source = "+".join(sorted(set(sources))) if sources else "jellyfin"
        return self.result(
            identity, items, source, "personal_mix" if seeds else "cold_start_random"
        )

    async def next_radio(self, identity, session_id, limit=20):
        # Lock each session to stop two concurrent clients receiving the same next batch.
        entry = self.radio_locks.setdefault(session_id, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                session = self.experience.radio(identity.user_id, session_id)
                result = await self.similar(
                    identity, session["seed"], min(100, limit + len(session["visited"])),
                    session["library"], session["visited"], record_exposure=False,
                )
                result["items"] = result["items"][:limit]
                result["count"] = len(result["items"])
                result["request_id"] = str(uuid.uuid4())
                self.experience.expose(identity.user_id, [i["Id"] for i in result["items"]],
                                       result["request_id"])
                visited = session["visited"] + [i["Id"] for i in result["items"]]
                self.experience.advance(identity.user_id, session_id, visited)
                result["session_id"] = session_id
                result["exhausted"] = not result["items"]
                return result
        finally:
            # Keep locks bounded. Idle sessions are persisted, not held in RAM forever.
            entry[1] -= 1
            if not entry[1]:
                self.radio_locks.pop(session_id, None)
