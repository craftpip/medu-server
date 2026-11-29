"""Everything made in a library stays in that library; All Libraries shows everything."""
import json

import httpx
import pytest

from medu_server import libraries
from medu_server.catalogue import Catalogue
from medu_server.config import Settings
from medu_server.experience import Experience
from medu_server.jellyfin import Identity
from tests.test_intelligence import world_client

MUSIC, OTHER = "7e64e319657a9516ec78490da03edccb", "3d77f3ddef894642ab5a457285d7d392"
RADIOS = "/backend/v1/radios"


def radio(key, **fields):
    return {"key": key, "title": key.split(":", 1)[1].title(), **fields}


async def test_radios_belong_to_the_library_they_were_made_in(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        await client.post(RADIOS, json={"radios": [
            radio("vibe:jazz", library_id=MUSIC, last_played=5),
            radio("vibe:jazz", library_id=OTHER, last_played=6, title="Other jazz"),
            radio("vibe:rock", library_id="", last_played=7)]})
        # Each library shows only its own; switching back brings them back unchanged.
        mine = (await client.get(RADIOS, params={"library_id": MUSIC})).json()["radios"]
        assert [(r["key"], r["title"]) for r in mine] == [("vibe:jazz", "Jazz")]
        other = (await client.get(RADIOS, params={"library_id": OTHER})).json()["radios"]
        assert [(r["key"], r["title"]) for r in other] == [("vibe:jazz", "Other jazz")]
        # All Libraries shows both libraries' radios and those made in All Libraries.
        every = (await client.get(RADIOS)).json()["radios"]
        assert [(r["key"], r["library_id"]) for r in every] == [
            ("vibe:rock", ""), ("vibe:jazz", OTHER), ("vibe:jazz", MUSIC)]
        # Removing it in one library leaves the other library's radio alone.
        await client.post(RADIOS, json={"radios": [
            radio("vibe:jazz", library_id=MUSIC, last_played=5, removed=10)]})
        assert (await client.get(RADIOS, params={"library_id": OTHER})).json()[
            "radios"][0]["removed"] == 0
        # An older app (no library_id) updates the radio where it already is.
        await client.post(RADIOS, json={"radios": [radio("vibe:rock", last_played=20)]})
        rock = [r for r in (await client.get(RADIOS)).json()["radios"] if r["key"] == "vibe:rock"]
        assert [(r["library_id"], r["last_played"]) for r in rock] == [("", 20)]


def catalogue_with_libraries(tmp_path):
    catalogue = Catalogue(Settings(jellyfin_url="http://jf", database_path=tmp_path / "c.db"),
                          httpx.AsyncClient())
    experience = Experience(catalogue)
    catalogue.set_meta("music_libraries", json.dumps([
        {"id": MUSIC, "name": "Music", "tracks": 3}, {"id": OTHER, "name": "Lib", "tracks": 1}]))
    with catalogue.db() as db:
        db.executemany("INSERT INTO track_library VALUES (?, ?)",
                       [("s1", MUSIC), ("s2", MUSIC), ("s3", MUSIC), ("s4", OTHER)])
    return catalogue, experience


class FakeJellyfin:
    def __init__(self, playlists, artist_counts):
        self.playlists, self.artist_counts = playlists, artist_counts
        self.requests = 0

    async def items(self, identity, **params):
        if params.get("IncludeItemTypes") == "Playlist":
            return {"Items": [{"Id": p} for p in self.playlists]}
        return {"TotalRecordCount": self.artist_counts.get((params["ArtistIds"],
                                                            params["ParentId"]), 0)}

    async def request(self, method, path, identity, **kwargs):
        self.requests += 1
        return {"Items": [{"Id": i} for i in self.playlists[path.split("/")[2]]]}


async def test_radios_saved_before_libraries_get_their_library(tmp_path):
    catalogue, experience = catalogue_with_libraries(tmp_path)
    experience.record_radio_stations("u", [
        {"key": "vibe:calm", "library_id": None, "last_played": 1, "removed": 0},
        {"key": "artist:a2", "library_id": None, "last_played": 2, "removed": 0}])
    jellyfin = FakeJellyfin({}, {("a2", OTHER): 4, ("a2", MUSIC): 1})
    await libraries.resolve_radios(catalogue, jellyfin, Identity("u", {}))
    # A search radio goes to the largest library; an artist radio to the artist's library.
    assert {r["key"]: r["library_id"] for r in experience.radio_stations("u")} == {
        "vibe:calm": MUSIC, "artist:a2": OTHER}


async def test_playlists_are_placed_by_their_songs_and_claims_win(tmp_path):
    catalogue, experience = catalogue_with_libraries(tmp_path)
    jellyfin = FakeJellyfin({"p1": ["s1", "s2", "s4"], "p2": ["s4"], "p3": [], "p4": ["s1"]}, {})
    libraries.claim_playlist(catalogue, "u", "p4", OTHER)  # made in OTHER, whatever it holds
    identity = Identity("u", {})
    assert await libraries.playlist_libraries(catalogue, jellyfin, identity) == {
        "p1": MUSIC, "p2": OTHER, "p3": MUSIC, "p4": OTHER}
    asked = jellyfin.requests
    # Placed once: the next call doesn't read the playlists again.
    await libraries.playlist_libraries(catalogue, jellyfin, identity)
    assert jellyfin.requests == asked == 3
    # A client saying where a playlist was made replaces a guess, but not another claim.
    libraries.claim_playlist(catalogue, "u", "p1", OTHER)
    libraries.claim_playlist(catalogue, "u", "p4", MUSIC)
    owners = libraries.playlist_owners(catalogue, "u")
    assert (owners["p1"], owners["p4"]) == (OTHER, OTHER)
    # Playlist activity carries the library, and an entry can claim one.
    experience.record_playlist_activity("u", {"p9": {"last_played": 1, "last_updated": 0,
                                                     "etag": "", "library_id": ""}})
    assert experience.playlist_activity("u")["p9"]["library_id"] == ""


@pytest.mark.parametrize("library", ["", MUSIC])
async def test_radio_library_query_is_validated(tmp_path, library):
    async with world_client(tmp_path) as (_, _, client):
        response = await client.get(RADIOS, params={"library_id": library or "bad id"})
        assert response.status_code == (422 if not library else 200)


async def test_track_library_lookup(tmp_path):
    catalogue, _ = catalogue_with_libraries(tmp_path)
    assert libraries.tracks(catalogue, ["s1", "s4", "nope"]) == {"s1": MUSIC, "s4": OTHER}


async def test_hydrate_keeps_only_the_library_songs_although_jellyfin_ignores_parent_id(
        tmp_path):
    from medu_server.jellyfin import Jellyfin
    catalogue, _ = catalogue_with_libraries(tmp_path)

    async def upstream(request):  # like the real server: ParentId is ignored with Ids
        ids = request.url.params["Ids"].split(",")
        return httpx.Response(200, json={"Items": [{"Id": i} for i in ids]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    jellyfin = Jellyfin(Settings(jellyfin_url="http://jf"), client,
                        lambda lib, ids: libraries.members(catalogue, lib, ids))
    identity = Identity("u", {})
    assert [i["Id"] for i in await jellyfin.hydrate(identity, ["s1", "s4"], OTHER)] == ["s4"]
    assert [i["Id"] for i in await jellyfin.hydrate(identity, ["s1", "s4"])] == ["s1", "s4"]
    # A library whose songs aren't known yet isn't filtered (nothing to filter with).
    assert len(await jellyfin.hydrate(identity, ["s1", "s4"], "unsynced")) == 2
