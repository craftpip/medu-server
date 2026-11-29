import re

import httpx

from .catalogue import Progress

ALBUMS = re.compile(r"Albums\s+(\d+)\s*/\s*(\d+)", re.I)


class ProviderUnavailable(Exception):
    pass


def number(value):
    numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
    return float(value) if numeric else None


def scores(text):
    """AudioMuse's "label:0.55,label:0.42" strings as a dict."""
    out = {}
    for part in str(text or "").split(","):
        label, _, value = part.rpartition(":")
        try:
            if label.strip():
                out[label.strip().casefold()[:48]] = float(value)
        except ValueError:
            continue
    return out


class AudioMuse:
    """Small, fixed-route adapter. Player tokens are never sent to AudioMuse."""

    def __init__(self, settings, client):
        self.settings, self.client = settings, client
        self.watch = None  # (task_id, Progress) for the analysis being estimated

    @property
    def configured(self):
        return bool(self.settings.audiomuse_url)

    async def call(self, method, path, *, params=None, json=None):
        if not self.configured:
            raise ProviderUnavailable("AudioMuse is not configured")
        params = {**(params or {})}
        if self.settings.audiomuse_server:
            params["server"] = self.settings.audiomuse_server
        headers = {}
        if self.settings.audiomuse_token:
            headers["Authorization"] = f"Bearer {self.settings.audiomuse_token}"
        try:
            response = await self.client.request(
                method, self.settings.audiomuse_url + path,
                params=params, json=json, headers=headers, timeout=45,
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError):
            raise ProviderUnavailable("AudioMuse is unavailable or not ready") from None

    async def similar(self, item_id, limit):
        data = await self.call("GET", "/api/similar_tracks", params={
            "item_id": item_id, "n": limit, "eliminate_duplicates": "true",
        })
        return self.candidates(data)

    async def vibe(self, query, limit, steering=()):
        """[(item_id, similarity)] best first. Steering terms re-rank what the words found."""
        body = {"query": query, "limit": limit}
        if steering:
            body["steering"] = [dict(term) for term in steering]
        data = await self.call("POST", "/api/clap/search", json=body)
        ids = self.candidates(data)
        rows = data.get("results", []) if isinstance(data, dict) else data
        scores = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and isinstance(row.get("item_id"), str):
                value = row.get("similarity")
                ok = isinstance(value, (int, float)) and not isinstance(value, bool)
                scores.setdefault(row["item_id"], float(value) if ok else None)
        return [(item_id, scores.get(item_id)) for item_id in ids]

    async def concepts(self):
        """The steering vocabulary validated on this library: terms only, no track data."""
        data = await self.call("GET", "/api/clap/concepts")
        if not isinstance(data, dict) or not data.get("available"):
            return None
        categories = []
        for group in data.get("categories") or []:
            if not isinstance(group, dict):
                continue
            terms = [str(t["term"])[:64] for t in group.get("terms") or []
                     if isinstance(t, dict) and isinstance(t.get("term"), str)]
            if terms:
                categories.append({"category": str(group.get("category") or "")[:32],
                                   "label": str(group.get("label") or "")[:64],
                                   "terms": terms[:100]})
        steps = [s for s in data.get("alpha_steps") or []
                 if isinstance(s, (int, float)) and not isinstance(s, bool)]
        max_terms = data.get("max_terms")
        return {"categories": categories, "weights": steps[:10] or [1, 2, 3, 5, 10],
                "max_terms": max_terms if isinstance(max_terms, int) else 10}

    async def suggestions(self):
        """Varied example queries AudioMuse worked out from this library ([] until ready)."""
        data = await self.call("GET", "/api/clap/top_queries")
        queries = data.get("queries") if isinstance(data, dict) else None
        return [q[:200] for q in queries or [] if isinstance(q, str) and q.strip()][:50]

    async def features(self, ids):
        """{item_id: sound features} for these songs. Titles/artists in the reply are dropped."""
        out = {}
        ids = list(dict.fromkeys(str(i) for i in ids))
        for start in range(0, len(ids), 200):
            data = await self.call("GET", "/api/sync", params={
                "ids": ",".join(ids[start:start + 200]), "include_embeddings": "false",
            })
            tracks = data.get("tracks") if isinstance(data, dict) else None
            if not isinstance(tracks, list):
                raise ProviderUnavailable("Unsupported AudioMuse response")
            for row in tracks:
                if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                    continue
                out[row["id"]] = {
                    "genres": scores(row.get("mood_vector")),
                    "moods": scores(row.get("other_features")),
                    "energy": number(row.get("energy")),
                    "tempo": number(row.get("tempo")),
                }
        return out

    @staticmethod
    def candidates(data):
        rows = data if isinstance(data, list) else (
            data.get("results", []) if isinstance(data, dict) else []
        )
        if not isinstance(rows, list):
            raise ProviderUnavailable("Unsupported AudioMuse response")
        # Only IDs are trusted; titles/artists/scores from the global index stay private.
        return [str(row["item_id"]) for row in rows[:1000]
                if isinstance(row, dict) and isinstance(row.get("item_id"), str)]

    async def status(self):
        return await self.call("GET", "/api/models")

    async def task(self, library_tracks=0):
        """The running (or most recent) AudioMuse task, reduced to progress fields."""
        data = await self.call("GET", "/api/active_tasks")
        if not isinstance(data, dict) or not data.get("task_id"):
            data = await self.call("GET", "/api/last_task")
        if not isinstance(data, dict) or not data.get("task_id"):
            return None
        details = data.get("details") if isinstance(data.get("details"), dict) else {}

        def number(value):
            numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
            return value if numeric else None

        message = str(details.get("status_message") or details.get("message") or "")
        running = number(data.get("running_time_seconds"))
        albums = ALBUMS.search(message)
        done, total = (int(albums[1]), int(albums[2])) if albums else (None, None)
        analyzed = number(details.get("tracks_analyzed"))
        songs = await self.songs_analyzed()
        busy = str(data.get("status") or "").upper() in {"RUNNING", "STARTED", "PROGRESS"}
        if songs is not None and library_tracks:
            # Live per-track count: moves every song, unlike the per-album counter.
            eta = self.estimate(busy, data["task_id"], songs, library_tracks - songs, 3600)
        elif analyzed is not None and total and done is not None and library_tracks:
            # Fallback: fresh tracks finish only per album, so watch a long window.
            remaining = max(0, total - done) * library_tracks / total
            eta = self.estimate(busy, data["task_id"], analyzed, remaining, 4 * 3600)
        else:
            eta = None
        errors = details.get("failed_album_errors")
        failed = number(details.get("failed_albums"))
        return {
            "task_id": str(data["task_id"])[:64],
            "failed_albums": int(failed) if failed is not None else None,
            "failed_reasons": ([str(e)[:300] for e in errors[:3]]
                               if isinstance(errors, list) else []),
            "task_type": str(data.get("task_type") or "")[:64],
            "status": str(data.get("status") or "")[:32],
            "progress": number(data.get("progress")),
            "message": message[:200],
            "tracks_analyzed": analyzed,
            "songs_analyzed": songs,
            "library_tracks": library_tracks or None,
            "running_seconds": running,
            "albums_done": done,
            "albums_total": total,
            "eta_seconds": eta,
        }

    async def songs_analyzed(self):
        """Songs in AudioMuse's index overall (not just this run), or None."""
        try:
            data = await self.call("GET", "/api/dashboard/summary")
            value = data["content"]["total_songs"]
        except (ProviderUnavailable, KeyError, TypeError):
            return None
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    async def knows(self, item_id):
        """Has AudioMuse analysed this track? True/False, or None when AudioMuse couldn't say
        (unreachable, or an unexpected error): never read None as "not analysed"."""
        if not self.configured:
            return None
        params = {"item_id": item_id, "n": 1}
        if self.settings.audiomuse_server:
            params["server"] = self.settings.audiomuse_server
        headers = ({"Authorization": f"Bearer {self.settings.audiomuse_token}"}
                   if self.settings.audiomuse_token else {})
        try:
            response = await self.client.get(self.settings.audiomuse_url + "/api/similar_tracks",
                                              params=params, headers=headers, timeout=30)
        except httpx.HTTPError:
            return None
        if response.status_code in (400, 404):
            return False
        if response.status_code != 200:
            return None
        try:
            return bool(self.candidates(response.json()))
        except ValueError:
            return None

    def estimate(self, busy, task_id, done, remaining, window):
        """Seconds left from the recent rate of real work.

        AudioMuse's running time survives worker restarts and already-analysed albums
        are skipped quickly, so whole-run time and album pace are both unreliable.
        """
        if not busy:
            self.watch = None
            return None
        task_id = str(task_id)
        if self.watch is None or self.watch[0] != task_id or (
            self.watch[1].samples and done < self.watch[1].samples[-1][1]
        ):
            self.watch = (task_id, Progress(window=window))
        progress = self.watch[1]
        progress.record(done)
        return progress.eta(0, max(0, remaining))

    async def start(self, recent_albums=0):
        result = await self.call(
            "POST", "/api/analysis/start", json={"num_recent_albums": recent_albums}
        )
        return {k: result[k] for k in ("task_id", "task_type", "status") if k in result}
