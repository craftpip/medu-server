from tests.test_intelligence import world_client

PATH = "/backend/v1/radios"
BOB = {"X-Emby-Token": "bob-token"}


def radio(key, **fields):
    return {"key": key, "title": key.split(":", 1)[1].title(), **fields}


async def test_radios_require_authentication(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        client.headers.clear()
        assert (await client.get(PATH)).status_code == 401
        assert (await client.post(PATH, json={"radios": [radio("vibe:jazz")]})).status_code == 401


async def test_radios_are_per_user_newest_first_and_forgotten(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        assert (await client.get(PATH)).json() == {"radios": []}
        await client.post(PATH, json={"radios": [
            radio("vibe:jazz", last_played=5, mine=True),
            radio("artist:a1", kind="artist", query="a1", image_id="a1", last_played=9)]})
        assert (await client.get(PATH, headers=BOB)).json() == {"radios": []}
        got = (await client.get(PATH)).json()["radios"]
        assert [r["key"] for r in got] == ["artist:a1", "vibe:jazz"]
        assert got[1] == {"key": "vibe:jazz", "title": "Jazz", "kind": "vibe", "query": "",
                          "tags": [], "steering": [], "mine": True, "image_id": "",
                          "library_id": None, "last_played": 5, "removed": 0}
        await client.post(PATH, json={"radios": [radio("vibe:rock", last_played=1)]}, headers=BOB)
        assert (await client.delete("/backend/v1/me/history")).status_code == 204
        assert (await client.get(PATH)).json() == {"radios": []}
        assert len((await client.get(PATH, headers=BOB)).json()["radios"]) == 1


async def test_radios_merge_newest_wins_and_removals_sync(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        await client.post(PATH, json={"radios": [
            radio("vibe:jazz", last_played=100, mine=True, image_id="img1", tags=["jazz"])]})
        # An older device: can't move it back, drop "mine" or blank the cover.
        merged = (await client.post(PATH, json={"radios": [
            radio("vibe:jazz", last_played=50, title="Old", tags=["old"])]})).json()["radios"][0]
        assert (merged["last_played"], merged["title"], merged["mine"], merged["image_id"],
                merged["tags"]) == (100, "Jazz", True, "img1", ["jazz"])
        # A newer play brings its details but keeps the cover if it has none.
        merged = (await client.post(PATH, json={"radios": [
            radio("vibe:jazz", last_played=200, title="Jazz Radio",
                  steering=[{"term": "jazz", "direction": "more"}])]})).json()["radios"][0]
        assert (merged["title"], merged["image_id"], merged["mine"]) == ("Jazz Radio", "img1", True)
        assert merged["steering"] == [{"term": "jazz", "direction": "more", "weight": 3}]
        # Removed on one device: every device sees the removal; playing again brings it back.
        merged = (await client.post(PATH, json={"radios": [
            radio("vibe:jazz", removed=300)]})).json()["radios"][0]
        assert (merged["last_played"], merged["removed"]) == (200, 300)
        merged = (await client.post(PATH, json={"radios": [
            radio("vibe:jazz", last_played=400)]})).json()["radios"][0]
        assert merged["last_played"] > merged["removed"]


async def test_radios_validation_and_cap(tmp_path):
    async with world_client(tmp_path) as (_, app, client):
        for bad in ({"radios": [{"key": "song:1"}]},
                    {"radios": [radio("vibe:x", last_played=-1)]},
                    {"radios": [radio("vibe:x", extra=1)]},
                    {"radios": [radio("vibe:x", image_id="../etc")]},
                    {"radios": [radio(f"vibe:{i}") for i in range(301)]}):
            assert (await client.post(PATH, json=bad)).status_code == 422
        app.state.experience.RADIO_STATIONS_LIMIT = 5
        await client.post(PATH, json={"radios": [radio(f"vibe:r{i}", last_played=i) for i in range(1, 9)]})
        kept = [r["key"] for r in (await client.get(PATH)).json()["radios"]]
        assert kept == ["vibe:r8", "vibe:r7", "vibe:r6", "vibe:r5", "vibe:r4"]
