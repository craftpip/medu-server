import json
from contextlib import asynccontextmanager

import httpx

from medu_server.app import create_app
from medu_server.config import Settings
from tests.test_intelligence import World, track

CONCEPTS = {
    "available": True, "alpha_steps": [1, 2, 3, 5, 10], "default_alpha": 3, "max_terms": 10,
    "categories": [
        {"category": "genre", "label": "Genre", "terms": [{"term": "jazz", "grounding": 0.1},
                                                          {"term": "rock", "grounding": 0}]},
        {"category": "mood", "label": "Mood", "terms": [{"term": "relaxed", "grounding": 0.2}]},
    ],
}


def sound(genres, relaxed=0.6, energy=0.6, tempo=110):
    return {"mood_vector": ",".join(f"{g}:{s}" for g, s in genres.items()),
            "other_features": f"danceable:0.6,aggressive:0.6,happy:0.6,party:0.6,"
                              f"relaxed:{relaxed},sad:0.6",
            "energy": energy, "tempo": tempo}


class TasteWorld(World):
    """Alice plays jazz; the rest of the library is rock. "hidden" is admin-only."""

    def __init__(self):
        super().__init__()
        self.tracks = {}
        for n in range(30):
            item = track(f"rock{n}", artist=f"Band{n % 10}")
            item["Genres"] = ["Rock"]
            self.tracks[item["Id"]] = item
        for n in range(6):
            item = track(f"jazz{n}", artist="Miles")
            item.update(Genres=["Jazz", "Bebop"], UserData={"PlayCount": 10 + n},
                        ArtistItems=[{"Id": "miles", "Name": "Miles"}])
            self.tracks[item["Id"]] = item
        hidden = track("hidden")
        hidden.update(Genres=["Polka"], UserData={"PlayCount": 999},
                      ArtistItems=[{"Id": "secret", "Name": "Secret Artist"}])
        self.tracks["hidden"] = hidden
        self.vibe_bodies = []
        self.vibe_rows = []
        self.sync_calls = 0

    def features(self, item_id):
        if item_id.startswith("jazz"):
            return sound({"jazz": 0.62, "instrumental": 0.55}, relaxed=0.75, energy=0.4, tempo=80)
        if item_id == "hidden":
            return sound({"polka": 0.9})
        return sound({"rock": 0.6, "alternative": 0.5},
                     relaxed=0.55 + (int(item_id[4:]) % 3) * 0.02,
                     energy=0.6 + (int(item_id[4:]) % 3) * 0.02,
                     tempo=120 + int(item_id[4:]) % 5)

    async def handle(self, request):
        path = request.url.path
        if request.url.host == "muse.test" and not self.down:
            assert request.headers.get("authorization") == "Bearer backend-only-secret"
            if path.endswith("/clap/search"):
                self.vibe_bodies.append(json.loads(await request.aread()))
                return httpx.Response(200, json={"results": [
                    {"item_id": i, "similarity": s, "title": "SECRET GLOBAL METADATA"}
                    for i, s in self.vibe_rows]})
            if path.endswith("/clap/concepts"):
                return httpx.Response(200, json=CONCEPTS)
            if path.endswith("/clap/top_queries"):
                return httpx.Response(200, json={"queries": ["smooth folk mid-tempo"],
                                                 "ready": True})
            if path.endswith("/api/sync"):
                self.sync_calls += 1
                ids = request.url.params["ids"].split(",")
                assert len(ids) <= 200
                return httpx.Response(200, json={"tracks": [
                    {"id": i, "title": "SECRET GLOBAL METADATA", **self.features(i)}
                    for i in ids]})
        user = request.headers.get("x-emby-token", "").removesuffix("-token")
        if request.url.host == "jellyfin.test" and path == f"/Users/{user}/Items":
            params = request.url.params
            values = [v for i, v in self.tracks.items() if i != "hidden" or user == "admin"]
            if params.get("Ids"):
                wanted = params["Ids"].split(",")
                values = [v for v in values if v["Id"] in wanted]
            if params.get("Filters") == "IsFavorite":
                values = [v for v in values if v["Id"] in {"jazz0", "jazz1"}]
            if params.get("Filters") == "IsPlayed":
                values = sorted((v for v in values if v.get("UserData")),
                                key=lambda v: -v["UserData"]["PlayCount"])
            if params.get("Genres"):
                values = [v for v in values if params["Genres"] in v.get("Genres", [])]
            values = values[:int(params.get("Limit", 1000))]
            return httpx.Response(200, json={"Items": values, "TotalRecordCount": len(values)})
        return await super().handle(request)


@asynccontextmanager
async def taste_client(tmp_path, *, provider=True):
    world = TasteWorld()
    config = Settings(
        jellyfin_url="http://jellyfin.test", database_path=tmp_path / "catalogue.sqlite3",
        audiomuse_url="http://muse.test" if provider else "",
        audiomuse_token="backend-only-secret", audiomuse_server="home-jellyfin",
    )
    app = create_app(config, transport=httpx.MockTransport(world.handle))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://gateway.test",
                                     headers={"X-Emby-Token": "alice-token"}) as client:
            yield world, app, client


async def test_vibe_drops_weak_matches_keeps_a_minimum_and_flags_poor_queries(tmp_path):
    async with taste_client(tmp_path) as (world, _, client):
        # Two close matches, then a long tail of a clearly different sound.
        world.vibe_rows = [("jazz0", 0.56), ("jazz1", 0.55)] + [
            (f"rock{n}", 0.30) for n in range(20)]
        data = (await client.post("/backend/v1/search/vibe",
                                  json={"query": "calm piano"})).json()
        ids = [i["Id"] for i in data["items"]]
        # jazz1 (same artist) is spaced out by diversify; the weak tail tops up to 10.
        assert ids[0] == "jazz0" and "jazz1" in ids and len(ids) == 10
        assert data["weak_match"] is False
        assert "SECRET" not in json.dumps(data)

        world.vibe_rows = [("rock1", 0.25), ("rock2", 0.24)]
        data = (await client.post("/backend/v1/search/vibe",
                                  json={"query": "bagpipes polka"})).json()
        assert data["weak_match"] is True and data["count"] == 2


async def test_vibe_steering_is_passed_through_and_validated(tmp_path):
    async with taste_client(tmp_path) as (world, _, client):
        world.vibe_rows = [("jazz0", 0.5)]
        response = await client.post("/backend/v1/search/vibe", json={
            "query": "calm", "steering": [{"term": "piano", "direction": "less"}]})
        assert response.status_code == 200
        assert world.vibe_bodies[-1]["steering"] == [
            {"term": "piano", "direction": "less", "weight": 3.0}]
        assert response.json()["steering"][0]["direction"] == "less"
        plain = await client.post("/backend/v1/search/vibe", json={"query": "calm"})
        assert "steering" not in plain.json() and "steering" not in world.vibe_bodies[-1]
        for bad in ({"term": "x", "direction": "sideways"}, {"term": ""},
                    {"term": "x", "weight": 50}):
            assert (await client.post("/backend/v1/search/vibe", json={
                "query": "calm", "steering": [bad]})).status_code == 422
        too_many = [{"term": f"t{n}"} for n in range(11)]
        assert (await client.post("/backend/v1/search/vibe", json={
            "query": "calm", "steering": too_many})).status_code == 422


async def test_liked_songs_move_up_among_near_ties_only(tmp_path):
    async with taste_client(tmp_path) as (world, _, client):
        await client.post("/backend/v1/feedback", json={"item_id": "rock3", "rating": "like"})
        world.vibe_rows = [("rock1", 0.500), ("rock2", 0.495), ("rock3", 0.492),
                           ("rock4", 0.300)]
        ids = [i["Id"] for i in (await client.post(
            "/backend/v1/search/vibe", json={"query": "x"})).json()["items"]]
        assert ids.index("rock3") == 0          # 0.492 + bonus beats 0.500
        world.vibe_rows = [("rock1", 0.60), ("rock3", 0.40)]
        ids = [i["Id"] for i in (await client.post(
            "/backend/v1/search/vibe", json={"query": "x"})).json()["items"]]
        assert ids == ["rock1", "rock3"]        # a like never beats a much better match


async def test_vibe_options_expose_only_library_vocabulary(tmp_path):
    async with taste_client(tmp_path) as (_, _, client):
        data = (await client.get("/backend/v1/search/vibe/options")).json()
        assert data["available"] is True
        assert data["concepts"]["categories"][0]["terms"] == ["jazz", "rock"]
        assert data["concepts"]["max_terms"] == 10
        assert data["suggestions"] == ["smooth folk mid-tempo"]
        assert (await client.get("/backend/v1/search/vibe/options",
                                 headers={"X-Emby-Token": "nobody"})).status_code == 401


async def test_taste_pills_describe_what_sets_the_listener_apart(tmp_path):
    async with taste_client(tmp_path) as (world, _, client):
        data = (await client.get("/backend/v1/taste")).json()
        labels = [p["label"] for p in data["pills"]]
        assert data["source"] == "audiomuse" and data["songs"] >= 6
        assert labels[0] in {"relaxed jazz", "mellow jazz", "slow-paced jazz"}
        jazz = next(p for p in data["pills"] if p["label"] == "jazz")
        assert jazz["kind"] == "vibe" and jazz["steering"] == [
            {"term": "jazz", "direction": "more", "weight": 3}]
        assert "rock" not in labels                  # in the library, not in her taste
        assert {p["kind"] for p in data["pills"]} == {"vibe", "artist"}   # no Jellyfin tags
        assert "Bebop" not in json.dumps(data)
        assert {"label": "Miles", "kind": "artist", "artist_id": "miles",
                "strength": 1.0} in data["pills"]
        # Songs she can't see never shape her profile.
        assert "polka" not in json.dumps(data).lower() and "Secret" not in json.dumps(data)
        assert "SECRET" not in json.dumps(data)


async def test_taste_is_cached_and_forgotten_on_feedback(tmp_path):
    async with taste_client(tmp_path) as (world, _, client):
        await client.get("/backend/v1/taste")
        before = world.sync_calls
        assert before > 0
        await client.get("/backend/v1/taste")
        assert world.sync_calls == before            # served from cache
        await client.post("/backend/v1/feedback", json={"item_id": "jazz0", "rating": "dislike"})
        await client.get("/backend/v1/taste")
        assert world.sync_calls > before             # a like or dislike rebuilds it
        await client.get("/backend/v1/taste?refresh=true")
        assert world.sync_calls > before + 1


async def test_taste_without_audiomuse_has_artist_pills_only(tmp_path):
    async with taste_client(tmp_path, provider=False) as (_, _, client):
        data = (await client.get("/backend/v1/taste")).json()
        assert data["source"] == "jellyfin"
        assert {p["kind"] for p in data["pills"]} == {"artist"}
        assert "hidden" not in json.dumps(data) and "Secret" not in json.dumps(data)
