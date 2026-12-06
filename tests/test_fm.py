from contextlib import asynccontextmanager

import httpx

from medu_server.app import create_app
from medu_server.config import Settings
from tests.test_intelligence import World

ADMIN = {"X-Emby-Token": "admin-token"}
BOB = {"X-Emby-Token": "bob-token"}
MINUTE = 60 * 10_000_000


class OnAir(World):
    """Songs with lengths, a playlist the admin made, and vibe search for any words."""

    def __init__(self):
        super().__init__()
        for n, item in enumerate(self.tracks.values()):
            item["RunTimeTicks"] = (3 + n) * MINUTE

    async def handle(self, request):
        if request.url.path == "/Playlists/p1/Items":
            return httpx.Response(200, json={"Items": [{"Id": "two"}, {"Id": "one"},
                                                       {"Id": "three"}]})
        if request.url.path == "/Playlists/mixed/Items":
            return httpx.Response(200, json={"Items": [{"Id": "hidden"}, {"Id": "one"}]})
        if request.url.path.endswith("/clap/search") and not self.down:
            rows = [{"item_id": i, "similarity": 0.5} for i in self.provider_ids]
            return httpx.Response(200, json={"results": rows})
        return await super().handle(request)


@asynccontextmanager
async def world_client(tmp_path):
    world = OnAir()
    config = Settings(jellyfin_url="http://jellyfin.test",
                      database_path=tmp_path / "catalogue.sqlite3",
                      audiomuse_url="http://muse.test", audiomuse_token="backend-only-secret",
                      audiomuse_server="home-jellyfin")
    app = create_app(config, transport=httpx.MockTransport(world.handle))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://gateway.test",
                                     headers={"X-Emby-Token": "alice-token"}) as client:
            yield world, app, client


async def make(client, **settings):
    response = await client.post("/backend/v1/admin/fm", headers=ADMIN,
                                 json={"name": "Night FM", **settings})
    assert response.status_code == 201, response.text
    return response.json()


async def test_only_admins_set_stations_up_and_settings_are_checked(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        body = {"name": "x", "source": "song", "item_id": "one"}
        assert (await client.post("/backend/v1/admin/fm", json=body)).status_code == 403
        assert (await client.get("/backend/v1/admin/fm")).status_code == 403
        for bad in ({"name": "x", "source": "song"}, {"name": "x", "source": "playlist"},
                    {"name": "x"}, {"name": "", "source": "song", "item_id": "one"},
                    {"name": "x", "source": "radio", "item_id": "one"}):
            response = await client.post("/backend/v1/admin/fm", headers=ADMIN, json=bad)
            assert response.status_code == 422, bad


async def test_a_single_song_loops_and_everyone_hears_the_same_moment(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        station = await make(client, source="song", item_id="one", frequency="98.3")
        assert (station["songs"], station["frequency"]) == (1, "98.3")
        alice = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        length = alice["now"]["seconds"]
        start = alice["now"]["start"] / 1000
        # Joined part way through the song, not at its start.
        assert alice["now"]["item"]["Id"] == "one" and start <= clock[0] < start + length
        assert [n["item"]["Id"] for n in alice["next"]] == ["one"] * 4
        assert alice["next"][0]["start"] / 1000 == start + length
        clock[0] += 30
        admin = (await client.get(f"/backend/v1/fm/{station['id']}", headers=ADMIN)).json()
        assert admin["now"]["start"] == alice["now"]["start"]
        assert admin["server_time"] == alice["server_time"] + 30_000
        assert "Path" not in str(admin) and "MediaSources" not in str(admin)


async def test_the_station_keeps_going_while_nobody_listens(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        station = await make(client, source="playlist", playlist_id="p1", order="in_order")
        first = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        order = [first["now"]["item"]["Id"]] + [n["item"]["Id"] for n in first["next"]]
        # In order: the playlist's order, round and round.
        cycle = ["two", "one", "three"]
        at = cycle.index(order[0])
        assert order == [cycle[(at + i) % 3] for i in range(5)]
        # Tuning in later lands on the song the plan has on air then.
        later = first["next"][1]
        clock[0] = later["start"] / 1000 + 5
        again = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        assert again["now"]["item"]["Id"] == later["item"]["Id"]
        assert again["now"]["start"] == later["start"]
        # Days later, back on air part way through a song.
        clock[0] += 3 * 86400
        back = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        assert back["now"]["start"] / 1000 <= clock[0] < (back["now"]["start"] / 1000
                                                          + back["now"]["seconds"])


async def test_shuffled_stations_from_a_sound_and_who_can_hear_them(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        world.tracks.update({f"x{i}": {**world.tracks["one"], "Id": f"x{i}", "Name": f"X{i}",
                                       "Artists": [f"a{i}"]} for i in range(8)})
        world.provider_ids = ["hidden", "one", "two", "three"] + [f"x{i}" for i in range(8)]
        station = await make(client, source="vibe", query="late night", size=6)
        assert station["songs"] == 6
        listing = (await client.get("/backend/v1/fm")).json()
        assert [s["name"] for s in listing["stations"]] == ["Night FM"]
        assert len(listing["stations"][0]["next"]) == 1
        # A station of songs a listener can't see doesn't show for them.
        hidden = await make(client, source="song", item_id="hidden")
        assert [s["id"] for s in (await client.get("/backend/v1/fm")).json()["stations"]] \
            == [station["id"]]
        assert (await client.get(f"/backend/v1/fm/{hidden['id']}")).status_code == 404
        # Shuffled: no song twice in a row within the rotation.
        plan = app.state.fm.schedule(station["id"])
        ids = [e[1] for e in plan]
        assert len(set(ids)) == len(ids)
        world.down = True
        response = await client.post("/backend/v1/admin/fm", headers=ADMIN,
                                     json={"name": "x", "query": "jazz"})
        assert response.status_code == 503


async def test_a_song_a_listener_cant_see_is_left_out_not_the_station(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        station = await make(client, source="playlist", playlist_id="mixed", order="in_order")
        path = f"/backend/v1/fm/{station['id']}"
        plan = (await client.get(path, headers=ADMIN)).json()
        songs = [plan["now"]] + plan["next"]
        hidden = next(s for s in songs if s["item"]["Id"] == "hidden")
        # While the song alice can't see is on air, her station starts at the one after it.
        clock[0] = hidden["start"] / 1000 + 5
        alice = (await client.get(path)).json()
        assert alice["now"]["item"]["Id"] == "one"
        assert alice["now"]["start"] == hidden["start"] + hidden["seconds"] * 1000
        assert alice["now"]["start"] > alice["server_time"]
        assert all(n["item"]["Id"] == "one" for n in alice["next"]) and alice["next"]
        listing = (await client.get("/backend/v1/fm")).json()["stations"]
        assert [s["now"]["item"]["Id"] for s in listing] == ["one"]
        assert len(listing[0]["next"]) == 1
        admin = (await client.get(path, headers=ADMIN)).json()
        assert admin["now"]["item"]["Id"] == "hidden" and len(admin["next"]) == 4


async def test_changing_and_removing_stations(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        station = await make(client, source="song", item_id="one")
        path = f"/backend/v1/admin/fm/{station['id']}"
        on_air = (await client.get(f"/backend/v1/fm/{station['id']}")).json()["now"]
        changed = await client.put(path, headers=ADMIN, json={
            "name": "Loop FM", "source": "playlist", "playlist_id": "p1"})
        assert changed.status_code == 200 and changed.json()["songs"] == 3
        # The song on air plays to its end; the new songs follow it.
        after = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        assert after["name"] == "Loop FM"
        assert after["now"]["start"] == on_air["start"]
        assert {n["item"]["Id"] for n in after["next"]} <= {"one", "two", "three"}
        assert (await client.post(path + "/refresh", headers=ADMIN)).status_code == 200
        listed = (await client.get("/backend/v1/admin/fm", headers=ADMIN)).json()["stations"]
        assert listed[0]["playlist_id"] == "p1"
        assert (await client.delete(path)).status_code == 403
        assert (await client.delete(path, headers=ADMIN)).status_code == 204
        assert (await client.get(f"/backend/v1/fm/{station['id']}")).status_code == 404
        assert (await client.get("/backend/v1/fm")).json()["stations"] == []
