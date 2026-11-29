import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from medu_server.app import create_app
from medu_server.config import Settings


def track(item_id, artist="Artist", library="music"):
    return {"Id": item_id, "Name": "Song " + item_id, "Artists": [artist], "Type": "Audio",
            "Album": "Album", "ParentId": library, "Path": "/private/music/song.flac",
            "MediaSources": [{"Path": "http://internal?api_key=secret"}]}


class World:
    def __init__(self):
        self.tracks = {i: track(i, artist=i) for i in ("seed", "one", "two", "three", "hidden")}
        self.provider_ids = ["hidden", "one", "two", "three", "one"]
        self.provider_calls = []
        self.playlists = []
        self.down = False

    async def handle(self, request):
        if request.url.host == "muse.test":
            self.provider_calls.append(request)
            assert request.headers.get("authorization") == "Bearer backend-only-secret"
            assert "x-emby-token" not in request.headers
            assert request.url.params["server"] == "home-jellyfin"
            if self.down:
                return httpx.Response(503)
            rows = [{"item_id": item_id, "title": "SECRET GLOBAL METADATA"}
                    for item_id in self.provider_ids]
            if request.url.path.endswith("/similar_tracks"):
                return httpx.Response(200, json=rows)
            if request.url.path.endswith("/clap/search"):
                assert json.loads(await request.aread())["query"] == "quiet piano"
                return httpx.Response(200, json={"results": rows})
            if request.url.path.endswith("/api/models"):
                return httpx.Response(200, json={"models": {"clap": {"enabled": True}}})
            if request.url.path.endswith("/api/active_tasks"):
                return httpx.Response(200, json={
                    "task_id": "job-1", "task_type": "main_analysis", "status": "RUNNING",
                    "progress": 42, "running_time_seconds": 12.5,
                    "details": {"status_message": "Albums 3/9", "tracks_analyzed": 30,
                                "log": ["SECRET GLOBAL METADATA"]},
                })
            if request.url.path.endswith("/api/dashboard/summary"):
                return httpx.Response(200, json={"content": {"total_songs": 40}})
            if request.url.path.endswith("/analysis/start"):
                return httpx.Response(202, json={"task_id": "job-1", "status": "queued"})
            raise AssertionError(str(request.url))
        token = request.headers.get("x-emby-token", "")
        user = token.removesuffix("-token")
        if request.url.path == "/Users/Me":
            if user not in {"alice", "bob", "admin"}:
                return httpx.Response(401)
            return httpx.Response(200, json={
                "Id": user, "Policy": {"IsAdministrator": user == "admin"}
            })
        if request.url.path == "/System/Info/Public":
            return httpx.Response(200, json={"Version": "test"})
        visible = {i: v for i, v in self.tracks.items() if i != "hidden" or user == "admin"}
        if request.url.path.startswith(f"/Users/{user}/Items/"):
            item_id = request.url.path.rsplit("/", 1)[1]
            if item_id in visible:
                return httpx.Response(200, json=visible[item_id])
            return httpx.Response(404)
        if request.url.path == f"/Users/{user}/Items":
            ids = request.url.params.get("Ids")
            values = ([visible[i] for i in ids.split(",") if i in visible]
                      if ids else list(visible.values()))
            if request.url.params.get("Filters") == "IsFavorite":
                values = [visible["seed"]]
            if request.url.params.get("ParentId"):
                values = [i for i in values if i["ParentId"] == request.url.params["ParentId"]]
            return httpx.Response(200, json={"Items": values, "TotalRecordCount": len(values)})
        if request.url.path == "/Items/seed/InstantMix":
            return httpx.Response(200, json={"Items": list(self.tracks.values())})
        if request.url.path == "/Playlists":
            self.playlists.append((user, json.loads(await request.aread())))
            return httpx.Response(200, json={"Id": "new-playlist"})
        if request.url.path.startswith("/Sessions/Playing"):
            return httpx.Response(204, stream=httpx.ByteStream(b""))
        if "/FavoriteItems/" in request.url.path or request.url.path.startswith("/UserFavoriteItems/"):
            body = json.dumps({"IsFavorite": request.method == "POST"}).encode()
            return httpx.Response(200, stream=httpx.ByteStream(body))
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")


@asynccontextmanager
async def world_client(tmp_path, *, provider=True):
    world = World()
    config = Settings(
        jellyfin_url="http://jellyfin.test", database_path=tmp_path / "catalogue.sqlite3",
        audiomuse_url="http://muse.test" if provider else "",
        audiomuse_token="backend-only-secret", audiomuse_server="home-jellyfin",
        replace_audio_suggestions=True,
    )
    app = create_app(config, transport=httpx.MockTransport(world.handle))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://gateway.test",
                                     headers={"X-Emby-Token": "alice-token"}) as client:
            yield world, app, client


async def test_similar_filters_restricted_items_and_uses_fresh_user_metadata(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        response = await client.get("/backend/v1/tracks/seed/similar")
        assert response.status_code == 200
        data = response.json()
        assert data["source"] == "audiomuse"
        assert [i["Id"] for i in data["items"]] == ["one", "two", "three"]
        assert "SECRET" not in response.text
        assert "Path" not in response.text and "MediaSources" not in response.text
        assert len(world.provider_calls) == 1


async def test_hidden_seed_rejected_before_provider_call(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        response = await client.get("/backend/v1/tracks/hidden/similar")
        assert response.status_code == 404
        assert not world.provider_calls


async def test_smart_instant_mix_preserves_jellyfin_shape_and_seed(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        response = await client.get("/Items/seed/InstantMix?UserId=alice&Limit=3")
        assert response.status_code == 200
        assert response.headers["X-Medu-Source"] == "audiomuse"
        assert [i["Id"] for i in response.json()["Items"]] == ["seed", "one", "two"]
        assert (await client.get("/Items/seed/InstantMix?UserId=bob")).status_code == 403


async def test_jellyfin_denial_is_not_bypassed_by_smart_mix(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        original = app.state.jellyfin.native_mix

        async def denied(*args, **kwargs):
            from fastapi import HTTPException
            raise HTTPException(403, "Forbidden by Jellyfin")

        app.state.jellyfin.native_mix = denied
        response = await client.get("/Items/seed/InstantMix")
        app.state.jellyfin.native_mix = original
        assert response.status_code == 403
        assert not world.provider_calls


async def test_provider_failure_has_labeled_permission_safe_native_fallback(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.down = True
        response = await client.get("/backend/v1/tracks/seed/similar")
        assert response.json()["source"] == "jellyfin"
        assert "hidden" not in response.text
        assert response.json()["reason"] == "genre_fallback"


async def test_vibe_permissions_library_scope_and_provider_unavailable(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.tracks["one"]["ParentId"] = "other"
        response = await client.post("/backend/v1/search/vibe", json={
            "query": "quiet piano", "library_id": "music", "limit": 10,
        })
        assert [i["Id"] for i in response.json()["items"]] == ["two", "three"]
        world.down = True
        assert (await client.post("/backend/v1/search/vibe",
                                  json={"query": "quiet piano"})).status_code == 503


async def test_dislikes_are_personal_and_hidden_item_feedback_denied(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        assert (await client.post("/backend/v1/feedback", json={
            "item_id": "hidden", "rating": "dislike",
        })).status_code == 404
        await client.post("/backend/v1/feedback", json={"item_id": "one", "rating": "dislike"})
        alice = await client.get("/backend/v1/tracks/seed/similar")
        bob = await client.get("/backend/v1/tracks/seed/similar",
                               headers={"X-Emby-Token": "bob-token"})
        assert "one" not in [i["Id"] for i in alice.json()["items"]]
        assert "one" in [i["Id"] for i in bob.json()["items"]]


async def test_radio_is_persistent_user_owned_no_repeats_and_serializes_requests(tmp_path):
    async with world_client(tmp_path) as (_, app, client):
        result = await client.post("/backend/v1/radio/sessions", json={"seed_id": "seed"})
        session = result.json()["session_id"]
        path = f"/backend/v1/radio/sessions/{session}/next?limit=1"
        assert (await client.post(path, headers={"X-Emby-Token": "bob-token"})).status_code == 404
        responses = await asyncio.gather(client.post(path), client.post(path))
        ids = [r.json()["items"][0]["Id"] for r in responses]
        assert len(set(ids)) == 2
        state = app.state.experience.radio("alice", session)
        assert state["visited"] == ids


async def test_playlist_uses_requester_order_and_rejects_hidden_items(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        response = await client.post("/backend/v1/playlists", json={
            "name": "Evening", "item_ids": ["three", "one"],
        })
        assert response.status_code == 201
        who, playlist = world.playlists[0]
        assert who == "alice" and playlist["UserId"] == "alice"
        assert playlist["Ids"] == ["three", "one"] and playlist["IsPublic"] is False
        response = await client.post("/backend/v1/playlists", json={
            "name": "No", "item_ids": ["hidden"],
        })
        assert response.status_code == 403 and len(world.playlists) == 1


async def test_events_deduplicate_and_history_deletion_is_user_scoped(tmp_path):
    async with world_client(tmp_path) as (_, app, client):
        payload = {"event_id": "offline-1", "item_id": "one", "kind": "listen",
                   "listened_seconds": 100}
        for _ in range(2):
            assert (await client.post("/backend/v1/events", json=payload)).status_code == 200
        await client.post("/backend/v1/events", json=payload,
                          headers={"X-Emby-Token": "bob-token"})
        with app.state.catalogue.db() as db:
            assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2
        assert (await client.delete("/backend/v1/me/history")).status_code == 204
        with app.state.catalogue.db() as db:
            assert db.execute("SELECT user_id FROM events").fetchone()[0] == "bob"


async def test_personal_suggestions_and_legacy_audio_suggestions(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        response = await client.get("/backend/v1/recommendations/home?limit=2")
        assert response.status_code == 200 and response.json()["count"] == 2
        assert response.json()["reason"] == "personal_mix"
        response = await client.get("/Items/Suggestions?mediaType=Audio&limit=2")
        assert response.status_code == 200
        assert len(response.json()["Items"]) == 2
        assert "hidden" not in response.text


async def test_admin_status_control_auth_and_no_secrets(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        assert (await client.get("/backend/v1/admin/status")).status_code == 403
        response = await client.get("/backend/v1/admin/status",
                                     headers={"X-Emby-Token": "admin-token"})
        assert response.json()["audiomuse"]["reachable"] is True
        assert response.json()["audiomuse"]["task"] == {
            "task_id": "job-1", "failed_albums": None, "failed_reasons": [],
            "task_type": "main_analysis", "status": "RUNNING", "progress": 42,
            "message": "Albums 3/9", "tracks_analyzed": 30, "songs_analyzed": 40,
            "library_tracks": None, "running_seconds": 12.5,
            "albums_done": 3, "albums_total": 9, "eta_seconds": None,
        }
        assert "backend-only-secret" not in response.text
        assert "SECRET GLOBAL METADATA" not in response.text
        response = await client.post("/backend/v1/admin/audiomuse/analysis", json={},
                                      headers={"X-Emby-Token": "admin-token"})
        assert response.status_code == 202 and response.json()["task_id"] == "job-1"


async def test_validation_size_limits_and_dashboard_security_headers(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        response = await client.post(
            "/backend/v1/search/vibe", json={"query": "x", "user_id": "bob"}
        )
        assert response.status_code == 422
        response = await client.post("/backend/v1/search/vibe", json={"query": "x", "limit": 99999})
        assert response.status_code == 422
        assert (await client.post("/backend/v1/events", content=b"x" * 70000)).status_code == 413
        response = await client.get("/backend/")
        assert response.status_code == 200 and "MĒDU Server" in response.text
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert response.headers["Cache-Control"] == "no-store"
        assert (await client.get("/backend/assets/app.js")).status_code == 200
        assert (await client.get("/backend/v1/ready")).status_code == 200
        assert (await client.get("/backend/openapi.json")).status_code == 200


async def test_no_provider_vibe_and_local_feature_label(tmp_path, monkeypatch):
    async with world_client(tmp_path, provider=False) as (_, app, client):
        assert (await client.post("/backend/v1/search/vibe",
                                  json={"query": "quiet piano"})).status_code == 503
        with app.state.catalogue.db() as db:
            for item_id, vector in [("seed", [1, 0]), ("one", [0.99, 0.01])]:
                db.execute("INSERT INTO tracks VALUES (?, '{}', 0)", (item_id,))
                db.execute("INSERT INTO acoustic_features VALUES (?, 'sig', 'spectral-v1', ?)",
                           (item_id, json.dumps(vector)))
        async def local_similarity(seed, limit):
            return ["one"]

        monkeypatch.setattr(app.state.acoustic, "similar", local_similarity)
        response = await client.get("/backend/v1/tracks/seed/similar")
        assert response.json()["source"] == "local_acoustic"
        assert [i["Id"] for i in response.json()["items"]] == ["one"]


async def test_proxy_playback_capture_is_user_scoped_and_does_not_store_tokens(tmp_path):
    async with world_client(tmp_path, provider=False) as (_, app, client):
        report = {"ItemId": "one", "PlaySessionId": "play-1", "PositionTicks": 0}
        assert (await client.post("/Sessions/Playing", json=report)).status_code == 204
        report["PositionTicks"] = 10_000_000
        assert (await client.post("/Sessions/Playing/Stopped", json=report)).status_code == 204
        with app.state.catalogue.db() as db:
            event = dict(db.execute("SELECT * FROM events").fetchone())
            assert event["user_id"] == "alice" and event["item_id"] == "one"
            assert "alice-token" not in json.dumps(event)


async def test_cross_origin_mutations_are_rejected_without_affecting_jellyfin(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        payload = {"item_id": "one", "rating": "like"}
        response = await client.post("/backend/v1/feedback", json=payload,
                                     headers={"Origin": "https://attacker.example"})
        assert response.status_code == 403
        response = await client.post("/backend/v1/feedback", json=payload,
                                     headers={"Origin": "http://gateway.test"})
        assert response.status_code == 200


async def test_radio_seed_must_belong_to_selected_library(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.tracks["seed"]["ParentId"] = "other"
        response = await client.post("/backend/v1/radio/sessions", json={
            "seed_id": "seed", "library_id": "music",
        })
        assert response.status_code == 404


async def test_explicit_seed_failures_never_leak_provider_items(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.provider_ids = ["hidden"]
        response = await client.get("/backend/v1/tracks/seed/similar")
        assert response.status_code == 200
        assert response.json()["source"] == "jellyfin"
        assert "hidden" not in response.text


@pytest.mark.parametrize("path", ["/backend/v1/me", "/backend/v1/tracks/seed/similar",
                                  "/backend/v1/recommendations/home"])
async def test_feature_endpoints_require_authentication(tmp_path, path):
    async with world_client(tmp_path) as (_, _, client):
        client.headers.clear()
        assert (await client.get(path)).status_code == 401


def test_audiomuse_eta_uses_fresh_work_and_survives_restarts(monkeypatch):
    from medu_server import catalogue as catalogue_module
    from medu_server.audiomuse import AudioMuse

    clock = [0.0]
    monkeypatch.setattr(catalogue_module.time, "monotonic", lambda: clock[0])
    muse = AudioMuse(None, None)
    assert muse.estimate(True, "t1", 900, 9100, 3600) is None
    clock[0] = 1000.0
    # 100 songs in 1000 s = 0.1/s with 9000 left.
    assert muse.estimate(True, "t1", 1000, 9000, 3600) == 90000.0
    # A counter that goes backwards (restart/reset) must not produce a rate.
    clock[0] = 1100.0
    assert muse.estimate(True, "t1", 0, 10000, 3600) is None
    assert muse.estimate(False, "t1", 10000, 0, 3600) is None


async def test_favouriting_a_track_through_the_gateway_is_a_like(tmp_path):
    """Any app's heart counts for recommendations; albums don't, and a dislike survives an un-favourite."""
    async with world_client(tmp_path, provider=False) as (_, app, client):
        ratings = lambda: app.state.experience.signals("alice")[0]
        assert (await client.post("/Users/alice/FavoriteItems/one")).status_code == 200
        assert ratings().get("one") == "like"
        assert (await client.delete("/Users/alice/FavoriteItems/one")).status_code == 200
        assert ratings().get("one") == "neutral"
        # The newer route works too.
        assert (await client.post("/UserFavoriteItems/two")).status_code == 200
        assert ratings().get("two") == "like"
        # Un-favouriting a disliked track leaves the dislike.
        app.state.experience.feedback("alice", "three", "dislike")
        assert (await client.delete("/Users/alice/FavoriteItems/three")).status_code == 200
        assert ratings().get("three") == "dislike"


async def test_admin_can_turn_on_audiomuse_after_sync(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        on = {"audiomuse_after_sync": True}
        admin = {"X-Emby-Token": "admin-token"}
        assert (await client.put("/backend/v1/admin/settings", json=on)).status_code == 403
        response = await client.put("/backend/v1/admin/settings", json=on, headers=admin)
        assert response.status_code == 200 and response.json()["audiomuse_after_sync"] is True
        status = (await client.get("/backend/v1/admin/status", headers=admin)).json()
        assert status["schedule"]["audiomuse_after_sync"] is True
        bogus = await client.put("/backend/v1/admin/settings", json={"bogus": 1}, headers=admin)
        assert bogus.status_code == 422
