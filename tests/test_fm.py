import asyncio
import json
from contextlib import asynccontextmanager

import httpx

from medu_server.app import create_app
from medu_server.config import Settings
from tests.test_intelligence import World

ADMIN = {"X-Emby-Token": "admin-token"}
BOB = {"X-Emby-Token": "bob-token"}
MINUTE = 60 * 10_000_000


class OnAir(World):
    """Songs with lengths, playlists the admin made, artists, genres and albums, and vibe
    search for any words."""

    def __init__(self):
        super().__init__()
        for n, item in enumerate(self.tracks.values()):
            item["RunTimeTicks"] = (3 + n) * MINUTE
        self.lists = {"p1": ["two", "one", "three"], "mixed": ["hidden", "one"],
                      "p2": ["three", "seed"]}
        # What Jellyfin's ArtistIds, GenreIds and AlbumIds filters find.
        self.by = {"ArtistIds": {"ar1": ["one", "two"], "ar2": ["two", "three"]},
                   "GenreIds": {"g1": ["one"], "g2": ["seed", "one"]},
                   "AlbumIds": {"al1": ["three", "one"], "al2": ["two"]}}
        self.kinds = {"ArtistIds": "MusicArtist", "GenreIds": "MusicGenre",
                      "AlbumIds": "MusicAlbum"}
        self.asked = []  # the lists of songs Jellyfin was asked for
        self.slow = None  # an asyncio.Event: Jellyfin answers for a playlist once it is set

    async def handle(self, request):
        path, params = request.url.path, request.url.params
        if path.startswith("/Playlists/") and path.endswith("/Items"):
            self.asked.append(path)
            if self.slow:
                await self.slow.wait()
            songs = self.lists.get(path.split("/")[2])
            if songs is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"Items": [{"Id": i} for i in songs]})
        if path.startswith("/Users/admin/Items/"):
            pick = path.rsplit("/", 1)[1]
            if pick in self.lists:
                return httpx.Response(200, json={"Id": pick, "Name": pick.upper(),
                                                 "Type": "Playlist"})
            for by, found in self.by.items():
                if pick in found:
                    return httpx.Response(200, json={"Id": pick, "Name": pick.upper(),
                                                     "Type": self.kinds[by]})
        for by, found in self.by.items():
            if path == "/Users/admin/Items" and params.get(by):
                self.asked.append(f"{by}={params[by]}")
                songs = [self.tracks[i] for i in found.get(params[by], []) if i in self.tracks]
                if params.get("ParentId"):
                    songs = [i for i in songs if i["ParentId"] == params["ParentId"]]
                return httpx.Response(200, json={"Items": songs[:int(params["Limit"])]})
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
        assert listed[0]["sources"] == [{"type": "playlist", "ids": ["p1"], "songs": 3,
                                          "picks": [{"id": "p1", "name": "P1"}]}]
        assert (await client.delete(path)).status_code == 403
        assert (await client.delete(path, headers=ADMIN)).status_code == 204
        assert (await client.get(f"/backend/v1/fm/{station['id']}")).status_code == 404
        assert (await client.get("/backend/v1/fm")).json()["stations"] == []


async def songs_of(app, station):
    with app.state.catalogue.db() as db:
        row = db.execute("SELECT songs FROM fm_stations WHERE id=?", (station["id"],)).fetchone()
    return [song[0] for song in json.loads(row["songs"])]


def of(kind, *ids):
    return {"type": kind, "ids": list(ids)}


async def test_several_playlists_each_song_once_and_one_playlist_as_before(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        station = await make(client, sources=[of("playlist", "p1", "p2", "p1")],
                             order="in_order")
        assert await songs_of(app, station) == ["two", "one", "three", "seed"]
        assert station["source"] == "playlist"
        assert station["sources"] == [{"type": "playlist", "ids": ["p1", "p2"], "songs": 4,
                                       "picks": [{"id": "p1", "name": "P1"},
                                                 {"id": "p2", "name": "P2"}]}]
        # The old ways of naming one source are still taken.
        old = await make(client, source="playlist", playlist_id="p2")
        assert old["sources"][0]["ids"] == ["p2"] and old["songs"] == 2
        loop = await make(client, source="song", item_id="one")
        assert (loop["source"], loop["sources"][0]["ids"], loop["songs"]) == ("song", ["one"], 1)
        world.provider_ids = ["one", "two", "three", "seed", "hidden"]
        sound = await make(client, query="late night", size=5)
        assert sound["source"] == "vibe" and sound["sources"][0]["query"] == "late night"
        for bad, status in (({"sources": [of("playlist")]}, 422),
                            ({"sources": [of("artist")]}, 422),
                            ({"sources": [{"type": "vibe"}]}, 422),
                            ({"sources": [of("song", "one"), of("genre")]}, 422),
                            ({"sources": [of("radio", "one")]}, 422),
                            ({"sources": [of("album", "bad id")]}, 422),
                            ({"sources": [of("playlist", "p1", "gone")]}, 404),
                            ({"sources": [of("song", "one"), of("artist", "gone")]}, 404),
                            ({"sources": [of("artist", "al1")]}, 422),
                            ({"sources": [of("song", "gone")]}, 422)):
            response = await client.post("/backend/v1/admin/fm", headers=ADMIN,
                                         json={"name": "x", **bad})
            assert response.status_code == status, bad
        gone = await client.post("/backend/v1/admin/fm", headers=ADMIN, json={
            "name": "x", "sources": [of("artist", "gone")]})
        assert "artist" in gone.json()["detail"] and "can't be found" in gone.json()["detail"]


async def test_a_station_stored_before_there_were_several_sources_still_plays(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        # As an older version stored it: one source, no refresh_hours, no state.
        data = {"name": "Old FM", "frequency": "", "description": "", "source": "playlist",
                "query": "", "steering": [], "size": 40, "playlist_id": "p1", "item_id": "",
                "order": "in_order", "library_id": ""}
        with app.state.catalogue.db() as db:
            db.execute("INSERT INTO fm_stations (id, data, songs, created, updated) VALUES "
                       "(?, ?, ?, ?, ?)", ("a" * 32, json.dumps(data), json.dumps(
                           [["two", 240.0, "two"], ["one", 180.0, "one"]]), clock[0], clock[0]))
            db.execute("INSERT INTO fm_stations (id, data, songs, created, updated) VALUES "
                       "(?, ?, ?, ?, ?)", ("b" * 32, json.dumps(
                           {**data, "name": "Old loop", "source": "song", "playlist_id": "",
                            "item_id": "one"}), json.dumps([["one", 180.0, "one"]]),
                           clock[0] + 1, clock[0] + 1))
        on_air = (await client.get(f"/backend/v1/fm/{'a' * 32}")).json()
        assert on_air["now"]["item"]["Id"] in {"one", "two"} and on_air["source"] == "playlist"
        loop = (await client.get(f"/backend/v1/fm/{'b' * 32}")).json()
        assert [n["item"]["Id"] for n in [loop["now"]] + loop["next"]] == ["one"] * 5
        listed, looped = (await client.get("/backend/v1/admin/fm",
                                           headers=ADMIN)).json()["stations"]
        assert listed["sources"] == [{"type": "playlist", "ids": ["p1"], "picks": [],
                                      "songs": 2}]
        assert looped["sources"][0]["ids"] == ["one"] and looped["next_refresh"] is None
        assert (listed["refresh_hours"], listed["read"]) == (24, 1_000_000_000)
        assert listed["next_refresh"] == listed["read"] + 24 * 3600 * 1000
        # A day on it reads its playlist again by itself, like the others; the loop doesn't.
        clock[0] += 25 * 3600
        await client.get("/backend/v1/admin/fm", headers=ADMIN)
        await app.state.fm.settle()
        assert await songs_of(app, listed) == ["two", "one", "three"]
        assert world.asked == ["/Playlists/p1/Items"]
        # Saving it unchanged from the dashboard doesn't read its songs again.
        world.asked.clear()
        saved = await client.put(f"/backend/v1/admin/fm/{'a' * 32}", headers=ADMIN, json={
            "name": "Old FM", "sources": [of("playlist", "p1")],
            "order": "in_order", "refresh_hours": 24})
        assert saved.status_code == 200 and world.asked == []


async def test_stations_of_artists_genres_and_albums(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        artists = await make(client, sources=[of("artist", "ar1", "ar2")])
        assert sorted(await songs_of(app, artists)) == ["one", "three", "two"]
        assert [p["name"] for p in artists["sources"][0]["picks"]] == ["AR1", "AR2"]
        assert artists["refresh_hours"] == 24
        genres = await make(client, sources=[of("genre", "g1", "g2")], refresh_hours=0)
        assert sorted(await songs_of(app, genres)) == ["one", "seed"]
        assert genres["refresh_hours"] == 0 and genres["next_refresh"] is None
        albums = await make(client, sources=[of("album", "al1", "al2")], order="in_order")
        assert await songs_of(app, albums) == ["three", "one", "two"]
        # Only the songs in the station's library.
        world.tracks["two"]["ParentId"] = "other"
        there = await make(client, sources=[of("artist", "ar1", "ar2")], library_id="other")
        assert await songs_of(app, there) == ["two"]
        # Bob hears what he can see of them, and none of how they were set up.
        heard = (await client.get(f"/backend/v1/fm/{artists['id']}", headers=BOB)).json()
        assert heard["source"] == "artist"
        listing = (await client.get("/backend/v1/fm", headers=BOB)).json()
        assert len(listing["stations"]) == 4
        for station in [heard] + listing["stations"]:
            assert set(station) == {"id", "name", "frequency", "description", "source", "order",
                                    "library_id", "songs", "seconds", "now", "next", "over",
                                    "server_time"}
            assert "ar1" not in json.dumps(station) and "AR1" not in json.dumps(station)
        assert (await client.get("/backend/v1/admin/fm", headers=BOB)).status_code == 403


async def test_a_station_mixes_sources_and_plays_each_song_once(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        world.tracks.update({f"x{i}": {**world.tracks["one"], "Id": f"x{i}", "Name": f"X{i}",
                                       "Artists": [f"a{i}"]} for i in range(8)})
        # The same recording filed twice: once is enough.
        world.tracks["twin"] = {**world.tracks["x0"], "Id": "twin"}
        world.provider_ids = [f"x{i}" for i in range(8)]
        world.by["ArtistIds"]["ar1"] = ["one", "two", "x1", "twin"]
        mix = await make(client, order="in_order", sources=[
            {"type": "vibe", "query": "late night", "size": 5}, of("playlist", "p1"),
            of("artist", "ar1"), of("song", "seed", "three", "hidden")])
        assert await songs_of(app, mix) == ["x0", "x1", "x2", "x3", "x4", "two", "one", "three",
                                            "seed", "hidden"]
        assert (mix["source"], mix["songs"], mix["refresh_hours"]) == ("mix", 10, 24)
        assert [(s["type"], s["songs"]) for s in mix["sources"]] == [
            ("vibe", 5), ("playlist", 3), ("artist", 4), ("song", 3)]
        assert mix["sources"][3]["picks"][0] == {"id": "seed", "name": "Song seed · seed"}
        # Several single songs: a station of its own, never read again by itself.
        songs = await make(client, sources=[of("song", "one"), of("song", "two", "one")],
                           refresh_hours=6)
        assert await songs_of(app, songs) == ["one", "two"]
        assert (songs["source"], songs["refresh_hours"]) == ("song", 0)
        # Alice hears the mix without the song she can't see.
        heard = (await client.get(f"/backend/v1/fm/{mix['id']}")).json()
        assert heard["source"] == "mix" and "sources" not in heard
        # Changing one source reads them all; changing only its name reads none.
        path = f"/backend/v1/admin/fm/{mix['id']}"
        body = {"name": "Mix FM", "order": "in_order", "sources": [
            {"type": "vibe", "query": "late night", "size": 5}, of("playlist", "p1"),
            of("artist", "ar1"), of("song", "seed", "three", "hidden")]}
        world.asked.clear()
        assert (await client.put(path, headers=ADMIN, json=body)).json()["name"] == "Mix FM"
        assert world.asked == []
        body["sources"][1] = of("playlist", "p2")
        changed = (await client.put(path, headers=ADMIN, json=body)).json()
        assert world.asked == ["/Playlists/p2/Items", "ArtistIds=ar1"]
        assert changed["songs"] == 10 and changed["sources"][1]["songs"] == 2


async def test_more_songs_than_a_source_brings_is_a_random_sample(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        world.tracks.update({f"x{i}": {**world.tracks["one"], "Id": f"x{i}", "Name": f"X{i}"}
                             for i in range(300)})
        world.by["GenreIds"]["g1"] = [f"x{i}" for i in range(300)]
        station = await make(client, sources=[of("genre", "g1")])
        first = await songs_of(app, station)
        assert station["songs"] == len(first) == 200
        path = f"/backend/v1/admin/fm/{station['id']}/refresh"
        assert (await client.post(path, headers=ADMIN)).json()["songs"] == 200
        assert set(await songs_of(app, station)) != set(first)


async def test_songs_are_read_again_when_due_and_not_before(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        station = await make(client, sources=[of("playlist", "p1")], refresh_hours=6)
        loop = await make(client, source="song", item_id="one", refresh_hours=6)
        assert loop["refresh_hours"] == 0 and loop["next_refresh"] is None
        assert station["next_refresh"] == station["read"] + 6 * 3600 * 1000
        path = f"/backend/v1/fm/{station['id']}"
        on_air = (await client.get(path)).json()["now"]
        world.lists["p1"] = ["one", "seed"]
        world.asked.clear()
        clock[0] += 5 * 3600
        for asking in (path, "/backend/v1/fm"):
            await client.get(asking, headers=ADMIN)
            await app.state.fm.settle()
        assert world.asked == [] and len(await songs_of(app, station)) == 3
        # Due, with the same song still on air (as if its songs were read that much earlier):
        # a listener's request starts it and doesn't wait; twice doesn't read twice.
        clock[0] = on_air["start"] / 1000 + 1
        with app.state.catalogue.db() as db:
            state = json.loads(db.execute("SELECT state FROM fm_stations WHERE id=?",
                                          (station["id"],)).fetchone()["state"])
            state["read"] = clock[0] - 6 * 3600 - 1
            db.execute("UPDATE fm_stations SET state=? WHERE id=?",
                       (json.dumps(state), station["id"]))
        world.slow = asyncio.Event()
        assert (await client.get(path)).json()["now"]["start"] == on_air["start"]
        await client.get("/backend/v1/fm")
        await client.get("/backend/v1/admin/fm", headers=ADMIN)
        assert len(await songs_of(app, station)) == 3
        world.slow.set()
        await app.state.fm.settle()
        assert world.asked == ["/Playlists/p1/Items"]
        assert await songs_of(app, station) == ["one", "seed"]
        # The song on air plays to its end, and the new songs follow it.
        after = (await client.get(path)).json()
        assert after["now"]["start"] == on_air["start"]
        assert {n["item"]["Id"] for n in after["next"]} <= {"one", "seed"}
        listed = (await client.get("/backend/v1/admin/fm", headers=ADMIN)).json()
        mine = next(s for s in listed["stations"] if s["id"] == station["id"])
        assert mine["read"] == listed["server_time"] == int(clock[0] * 1000)
        assert mine["next_refresh"] == mine["read"] + 6 * 3600 * 1000
        assert mine["refresh_error"] == "" and mine["songs"] == 2


async def test_nobody_reads_songs_again_until_an_administrator_has_been(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        station = await make(client, sources=[of("playlist", "p1")], refresh_hours=6)
        app.state.fm.admin = None  # as after a restart
        world.asked.clear()
        clock[0] += 7 * 3600
        await client.get("/backend/v1/fm")
        await app.state.fm.settle()
        assert world.asked == []
        await client.get(f"/backend/v1/fm/{station['id']}", headers=ADMIN)
        await app.state.fm.settle()
        assert world.asked == ["/Playlists/p1/Items"]


async def test_a_refresh_that_fails_keeps_the_songs_and_waits_before_trying_again(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        station = await make(client, sources=[of("playlist", "p1", "p2")], refresh_hours=6)
        path = f"/backend/v1/fm/{station['id']}"

        async def listed():
            await app.state.fm.settle()
            stations = (await client.get("/backend/v1/admin/fm", headers=ADMIN)).json()
            await app.state.fm.settle()
            return stations["stations"][0]

        del world.lists["p2"]  # the playlist is deleted in Jellyfin
        world.asked.clear()
        clock[0] += 7 * 3600
        assert (await client.get(path)).status_code == 200
        await app.state.fm.settle()
        assert len(await songs_of(app, station)) == 4
        failed = clock[0]
        with app.state.catalogue.db() as db:
            state = json.loads(db.execute("SELECT state FROM fm_stations").fetchone()["state"])
        assert state.get("failures") == 1 and "playlist" in state["error"]
        # Not on every request: a quarter of an hour later, then half an hour after that.
        tries = len(world.asked)
        clock[0] += 14 * 60
        mine = await listed()
        assert len(world.asked) == tries
        assert "can't be found" in mine["refresh_error"]
        assert mine["refresh_failed"] == int(failed * 1000)
        assert mine["next_refresh"] == int((failed + 15 * 60) * 1000)
        assert mine["songs"] == 4 and mine["read"] == station["read"]
        clock[0] += 2 * 60
        await client.get(path)
        await app.state.fm.settle()
        assert len(world.asked) > tries
        tries = len(world.asked)
        clock[0] += 20 * 60
        assert (await listed())["next_refresh"] == int((failed + 46 * 60) * 1000)
        assert len(world.asked) == tries
        # Nothing left that can go on air is a failure too.
        world.lists["p2"] = []
        world.lists["p1"] = []
        clock[0] += 3600
        await listed()
        mine = await listed()
        assert "no songs" in mine["refresh_error"] and mine["songs"] == 4
        # It works again: the failure is forgotten.
        world.lists["p2"] = ["seed"]
        clock[0] += 6 * 3600
        await listed()
        mine = await listed()
        assert (mine["refresh_error"], mine["refresh_failed"], mine["songs"]) == ("", None, 1)
        assert mine["read"] == int(clock[0] * 1000)


async def test_a_source_that_cant_be_read_keeps_its_songs_while_the_others_refresh(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        world.tracks.update({f"x{i}": {**world.tracks["one"], "Id": f"x{i}", "Name": f"X{i}",
                                       "Artists": [f"a{i}"]} for i in range(6)})
        world.provider_ids = [f"x{i}" for i in range(6)]
        station = await make(client, order="in_order", refresh_hours=6, sources=[
            {"type": "vibe", "query": "late night", "size": 5}, of("playlist", "p1"),
            of("song", "seed")])
        path = f"/backend/v1/fm/{station['id']}"
        on_air = (await client.get(path)).json()["now"]
        sound = (await songs_of(app, station))[:5]
        world.down = True  # AudioMuse is down, and the playlist has changed
        world.lists["p1"] = ["three"]
        clock[0] = on_air["start"] / 1000 + 1
        with app.state.catalogue.db() as db:
            state = json.loads(db.execute("SELECT state FROM fm_stations").fetchone()["state"])
            state["read"] = clock[0] - 7 * 3600
            db.execute("UPDATE fm_stations SET state=?", (json.dumps(state),))
        await client.get(path)
        await app.state.fm.settle()
        assert await songs_of(app, station) == sound + ["three", "seed"]
        assert (await client.get(path)).json()["now"]["start"] == on_air["start"]
        mine = (await client.get("/backend/v1/admin/fm", headers=ADMIN)).json()["stations"][0]
        await app.state.fm.settle()
        assert mine["refresh_error"].startswith('The sound "late night": ')
        assert "AudioMuse" in mine["refresh_error"]
        assert [s["songs"] for s in mine["sources"]] == [5, 1, 1]
        # The rest was read, and the sound is tried again soon, not in six hours.
        assert mine["read"] == mine["refresh_failed"] == int(clock[0] * 1000)
        assert mine["next_refresh"] == mine["read"] + 15 * 60 * 1000
        # "Read songs again" says so too, and once AudioMuse is back it is forgotten.
        again = await client.post(f"/backend/v1/admin/fm/{station['id']}/refresh",
                                  headers=ADMIN)
        assert again.status_code == 200 and "AudioMuse" in again.json()["refresh_error"]
        world.down = False
        clock[0] += 31 * 60
        await client.get(path)
        await app.state.fm.settle()
        mine = (await client.get("/backend/v1/admin/fm", headers=ADMIN)).json()["stations"][0]
        assert (mine["refresh_error"], mine["songs"]) == ("", 7)
        assert mine["next_refresh"] == mine["read"] + 6 * 3600 * 1000


async def test_a_sound_read_again_brings_other_songs_and_keeps_what_it_has_if_it_cant(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        world.tracks.update({f"x{i}": {**world.tracks["one"], "Id": f"x{i}", "Name": f"X{i}",
                                       "Artists": [f"a{i}"]} for i in range(40)})
        world.provider_ids = [f"x{i}" for i in range(40)]
        station = await make(client, source="vibe", query="late night", size=6)
        first = await songs_of(app, station)
        # Made from the best matches; read again, from any that have that sound.
        assert first == [f"x{i}" for i in range(6)] and station["refresh_hours"] == 24
        clock[0] += 25 * 3600
        await client.get("/backend/v1/fm", headers=ADMIN)
        await app.state.fm.settle()
        second = await songs_of(app, station)
        assert len(second) == 6 and second != first
        # AudioMuse is down, then finds too little: the station keeps its songs.
        for broken in ("down", "few"):
            world.down = broken == "down"
            world.provider_ids = ["x1", "x2"]
            clock[0] += 25 * 3600
            await client.get("/backend/v1/fm", headers=ADMIN)
            await app.state.fm.settle()
            assert await songs_of(app, station) == second
            listed = (await client.get("/backend/v1/admin/fm", headers=ADMIN)).json()
            await app.state.fm.settle()
            assert ("AudioMuse" if world.down else "Only 2 songs") \
                in listed["stations"][0]["refresh_error"]
