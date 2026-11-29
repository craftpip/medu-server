"""What a listener is into, in words: pills the dashboard and apps can show and click.

The profile compares the songs a user actually likes, favourites and plays against a
random sample of the music they can see, so a pill says what is *distinctive* about
their taste rather than what their library happens to be full of. Sound pills come
from AudioMuse's analysis of the audio; Jellyfin genre tags are not used.
"""
import math
import time
from collections import Counter, defaultdict

from .audiomuse import ProviderUnavailable
from .jellyfin import key

# AudioMuse's six mood scores, as words that read well in a pill and in a CLAP query.
MOOD_WORDS = {"relaxed": "relaxed", "sad": "melancholic", "happy": "upbeat",
              "danceable": "danceable", "party": "party", "aggressive": "intense"}
GENRE_WORDS = {"female vocalists": "female vocals", "male vocalists": "male vocals",
               "hip-hop": "hip hop", "rnb": "r&b"}
# Words that contradict each other in one pill ("melancholic upbeat").
OPPOSITES = [{"melancholic", "upbeat"}, {"relaxed", "intense"}, {"relaxed", "party"},
             {"mellow", "high-energy"}, {"mellow", "party"}, {"slow-paced", "fast-paced"},
             {"melancholic", "party"}]


def mean_and_spread(values):
    if not values:
        return None, None
    mean = sum(values) / len(values)
    spread = math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))
    return mean, spread


class Taste:
    TTL = 15 * 60
    SEEDS = 100       # per source: favourites, most played
    SAMPLE = 300      # library sample the user's songs are compared with
    MAX_CACHED = 500

    def __init__(self, jellyfin, provider, experience):
        self.jellyfin, self.provider, self.experience = jellyfin, provider, experience
        self.cache = {}

    def forget(self, user_id):
        for cache_key in [k for k in self.cache if k[0] == user_id]:
            self.cache.pop(cache_key, None)

    def cached(self, user_id, library_id=None):
        entry = self.cache.get((user_id, library_id or ""))
        return entry[1] if entry and time.monotonic() - entry[0] < self.TTL else None

    async def profile(self, identity, library_id=None, refresh=False):
        if not refresh and (hit := self.cached(identity.user_id, library_id)):
            return hit
        profile = await self.build(identity, library_id)
        if len(self.cache) >= self.MAX_CACHED:
            self.cache.pop(min(self.cache, key=lambda k: self.cache[k][0]))
        self.cache[(identity.user_id, library_id or "")] = (time.monotonic(), profile)
        return profile

    async def seeds(self, identity, library_id):
        """{id: weight} and the hydrated, user-visible items behind them."""
        feedback, recent, _ = self.experience.signals(identity.user_id)
        scope = {"ParentId": library_id} if library_id else {}
        favourites = await self.jellyfin.items(
            identity, Filters="IsFavorite", Limit=self.SEEDS, **scope)
        played = await self.jellyfin.items(
            identity, Filters="IsPlayed", SortBy="PlayCount", SortOrder="Descending",
            Limit=self.SEEDS, **scope)
        liked = [i for i, rating in feedback.items() if rating == "like"]
        disliked = {key(i) for i, rating in feedback.items() if rating == "dislike"}
        candidates = liked + recent + [i["Id"] for i in favourites.get("Items", [])]
        candidates += [i["Id"] for i in played.get("Items", [])]
        items = await self.jellyfin.hydrate(identity, candidates, library_id)
        recent_counts = Counter(key(i) for i in recent)
        liked = {key(i) for i in liked}
        weights = {}
        for item in items:
            item_id = key(item["Id"])
            if item_id in disliked:
                continue
            data = item.get("UserData") or {}
            weight = 1 + math.log1p(max(0, data.get("PlayCount") or 0))
            weight += 2 if item_id in liked or data.get("IsFavorite") else 0
            weight += 0.5 * min(5, recent_counts.get(item_id, 0))
            weights[item_id] = weight
        return weights, [i for i in items if key(i["Id"]) in weights]

    async def build(self, identity, library_id):
        weights, items = await self.seeds(identity, library_id)
        if not items:
            return {"pills": [], "source": "none", "reason": "not_enough_listening",
                    "songs": 0, "artists": []}
        sample = (await self.jellyfin.items(
            identity, SortBy="Random", Limit=self.SAMPLE,
            **({"ParentId": library_id} if library_id else {}),
        )).get("Items", [])
        pills, source = [], "jellyfin"
        if self.provider.configured:
            try:
                pills = await self.sound_pills(weights, sample)
                source = "audiomuse" if pills else source
            except ProviderUnavailable:
                pass
        artists = self.artist_pills(weights, items)
        return {"pills": pills + artists, "source": source, "reason": "listening_profile",
                "songs": len(items), "artists": [p["artist_id"] for p in artists]}

    async def sound_pills(self, weights, sample):
        """Pills from AudioMuse's per-song genre and mood scores."""
        sample_ids = [key(i["Id"]) for i in sample if i.get("Id")]
        features = {key(k): v for k, v in
                    (await self.provider.features(list(weights) + sample_ids)).items()}
        mine = {i: w for i, w in weights.items() if i in features}
        base = [features[i] for i in sample_ids if i in features]
        if len(mine) < 3:
            return []
        total = sum(mine.values())

        genres = defaultdict(float)
        for item_id, weight in mine.items():
            for label, score in features[item_id]["genres"].items():
                genres[label] += weight * score / total
        base_genres = defaultdict(float)
        for row in base:
            for label, score in row["genres"].items():
                base_genres[label] += score / len(base)

        def lift(label):
            return min(2.0, max(0.5, (genres[label] + 0.02) / (base_genres[label] + 0.02)))

        ranked = sorted((g for g in genres if genres[g] >= 0.05),
                        key=lambda g: genres[g] * lift(g), reverse=True)[:4]

        # Moods are all scored ~0.6, so only a clear lean away from the library counts.
        leaning = []
        if len(base) >= 20:
            def lean(read):
                values = [read(features[i]) for i in mine]
                values = [v for v in values if v is not None]
                ref, spread = mean_and_spread([v for v in map(read, base) if v is not None])
                if not values or ref is None:
                    return 0
                return (sum(values) / len(values) - ref) / (spread or 1)
            for mood, word in MOOD_WORDS.items():
                z = lean(lambda f, m=mood: f["moods"].get(m))
                if z >= 0.3:
                    leaning.append((z, word))
            for read, high, low in ((lambda f: f["energy"], "high-energy", "mellow"),
                                    (lambda f: f["tempo"], "fast-paced", "slow-paced")):
                z = lean(read)
                if abs(z) >= 0.4:
                    leaning.append((abs(z), high if z > 0 else low))
        picked = []
        for _, word in sorted(leaning, reverse=True):
            if len(picked) < 2 and not any({word, p} in OPPOSITES for p in picked):
                picked.append(word)
        leaning = picked

        words = [GENRE_WORDS.get(g, g) for g in ranked]
        strength = {GENRE_WORDS.get(g, g): genres[g] for g in ranked}
        top = max(strength.values(), default=1) or 1
        pills = []
        for mood in leaning[:1]:
            # Skip echoes such as "danceable dance" or "party party".
            for genre in [g for g in words if g[:4] != mood[:4]][:2]:
                pills.append({"label": f"{mood} {genre}", "kind": "vibe",
                              "query": f"{mood} {genre}", "strength": 1.0,
                              "terms": [genre, mood]})
        for genre in words:
            pills.append({"label": genre, "kind": "vibe", "query": f"{genre} music",
                          "strength": round(strength[genre] / top, 2), "terms": [genre]})
        if leaning:
            phrase = " ".join(leaning)
            pills.append({"label": phrase, "kind": "vibe", "query": f"{phrase} music",
                          "strength": 0.6, "terms": leaning})
        return pills

    @staticmethod
    def artist_pills(weights, items):
        artists, names, songs = Counter(), {}, Counter()
        for item in items:
            for artist in (item.get("ArtistItems") or [])[:1]:
                if isinstance(artist, dict) and artist.get("Id") and artist.get("Name"):
                    artists[artist["Id"]] += weights[key(item["Id"])]
                    names[artist["Id"]] = artist["Name"]
                    songs[artist["Id"]] += 1
        ranked = [a for a, _ in artists.most_common() if songs[a] >= 2][:5]
        top = artists[ranked[0]] if ranked else 1
        return [{"label": names[a][:48], "kind": "artist", "artist_id": a,
                 "strength": round(artists[a] / top, 2)} for a in ranked]
