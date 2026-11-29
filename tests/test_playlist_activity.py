from tests.test_intelligence import world_client

PATH = "/backend/v1/playlists/activity"
BOB = {"X-Emby-Token": "bob-token"}


async def test_playlist_activity_requires_authentication(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        client.headers.clear()
        assert (await client.get(PATH)).status_code == 401
        response = await client.post(PATH, json={"activity": {"p1": {"last_played": 1}}})
        assert response.status_code == 401


async def test_playlist_activity_is_per_user(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        assert (await client.get(PATH)).json() == {"activity": {}}
        await client.post(PATH, json={"activity": {"p1": {"last_played": 5}}})
        assert (await client.get(PATH, headers=BOB)).json() == {"activity": {}}
        assert (await client.get(PATH)).json()["activity"] == {
            "p1": {"last_played": 5, "last_updated": 0, "etag": "", "library_id": None}}
        # Forgetting history clears it too, for that user only.
        await client.post(PATH, json={"activity": {"p2": {"last_played": 1}}}, headers=BOB)
        assert (await client.delete("/backend/v1/me/history")).status_code == 204
        assert (await client.get(PATH)).json() == {"activity": {}}
        assert list((await client.get(PATH, headers=BOB)).json()["activity"]) == ["p2"]


async def test_playlist_activity_newest_wins(tmp_path):
    async with world_client(tmp_path) as (_, _, client):
        await client.post(PATH, json={"activity": {
            "p1": {"last_played": 200, "last_updated": 100, "etag": "new"}}})
        # An older device must not move anything back, nor replace the newer etag.
        merged = (await client.post(PATH, json={"activity": {
            "p1": {"last_played": 50, "last_updated": 90, "etag": "old"}}})).json()
        assert merged["activity"]["p1"] == {"last_played": 200, "last_updated": 100,
                                            "etag": "new", "library_id": None}
        # Each field advances on its own; a newer change brings its etag along.
        await client.post(PATH, json={"activity": {
            "p1": {"last_played": 10, "last_updated": 300, "etag": "newer"}}})
        await client.post(PATH, json={"activity": {"p1": {"last_played": 400}}})
        assert (await client.get(PATH)).json()["activity"]["p1"] == {
            "last_played": 400, "last_updated": 300, "etag": "newer", "library_id": None}


async def test_playlist_activity_batch_import_validation_and_cap(tmp_path):
    async with world_client(tmp_path) as (_, app, client):
        batch = {f"p{i}": {"last_played": i, "last_updated": 0, "etag": f"e{i}"}
                 for i in range(1, 301)}
        response = await client.post(PATH, json={"activity": batch})
        assert response.status_code == 200
        assert len(response.json()["activity"]) == 300
        assert (await client.get(PATH)).json()["activity"]["p7"]["etag"] == "e7"
        for bad in ({"activity": {"bad id!": {"last_played": 1}}},
                    {"activity": {"p1": {"last_played": -1}}},
                    {"activity": {"p1": {"last_played": 1, "extra": 1}}},
                    {"activity": {f"x{i}": {} for i in range(501)}}):
            assert (await client.post(PATH, json=bad)).status_code == 422
        app.state.experience.PLAYLIST_ACTIVITY_LIMIT = 100
        await client.post(PATH, json={"activity": {"p0": {"last_updated": 1000}}})
        kept = (await client.get(PATH)).json()["activity"]
        assert len(kept) == 100
        assert "p0" in kept and "p300" in kept and "p200" not in kept
