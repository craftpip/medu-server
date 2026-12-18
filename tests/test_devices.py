import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from medu_server.app import create_app
from medu_server.config import Settings
from medu_server.devices import client_info, jellyfin_time

TICKS = 10_000_000
TOKENS = {"alice-token": "alice", "bob-token": "bob"}


def auth(device, token="alice-token", name="Desk"):
    return {"Authorization": f'MediaBrowser Client="MEDU", Device="{name}", '
                             f'DeviceId="{device}", Version="1", Token="{token}"'}


def session(sid, device, user="alice", item=None, paused=False, remote=True, queue=None,
            position=0):
    data = {"Id": sid, "DeviceId": device, "DeviceName": device.title(), "Client": "MEDU",
            "UserId": user, "SupportsRemoteControl": remote,
            "PlayState": {"IsPaused": paused, "PositionTicks": position * 10_000_000,
                          "VolumeLevel": 70}}
    if item:
        data["NowPlayingItem"] = {"Id": item, "Name": item.title(), "Artists": ["Band"],
                                  "RunTimeTicks": 300 * 10_000_000}
        data["NowPlayingQueue"] = [{"Id": i, "PlaylistItemId": f"p{n}"}
                                   for n, i in enumerate(queue or [item])]
    return data


class World:
    def __init__(self):
        self.sessions = []
        self.commands = []
        self.failing = ()       # path suffixes that answer 500
        self.slow = {}          # path -> seconds Jellyfin takes to answer it

    async def handle(self, request):
        user = TOKENS.get(request.headers.get("x-emby-token", ""))
        header = request.headers.get("authorization", "")
        for token, name in TOKENS.items():
            if f'Token="{token}"' in header:
                user = name
        if user is None:
            return httpx.Response(401)
        path = request.url.path
        if path in self.slow:
            await asyncio.sleep(self.slow[path])
        if self.failing and path.endswith(self.failing):
            return httpx.Response(500)
        if path == "/Users/Me":
            return httpx.Response(200, json={"Id": user, "Policy": {"IsAdministrator": False}})
        if path == "/Sessions" and request.method == "GET":
            return httpx.Response(200, json=self.sessions)
        if path.startswith("/Sessions/Playing"):
            return httpx.Response(204, stream=httpx.ByteStream(b""))
        if path.startswith("/Sessions/") and request.method == "POST":
            body = await request.aread()
            self.commands.append((path, dict(request.url.params),
                                  json.loads(body) if body else None))
            return httpx.Response(204)
        if path == f"/Users/{user}/Items":
            ids = request.url.params["Ids"].split(",")
            return httpx.Response(200, json={"Items": [
                {"Id": i, "Name": i.title(), "Artists": ["Band"]} for i in ids if i != "hidden"]})
        if path.startswith(f"/Users/{user}/Items/"):
            return httpx.Response(200, json={"Id": path.rsplit("/", 1)[1], "Type": "Audio"})
        raise AssertionError(f"Unexpected request: {request.method} {path}")


@asynccontextmanager
async def world_client(tmp_path, **overrides):
    world = World()
    config = Settings(jellyfin_url="http://jellyfin.test",
                      database_path=tmp_path / "catalogue.sqlite3", **overrides)
    app = create_app(config, transport=httpx.MockTransport(world.handle))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://gateway.test") as client:
            yield world, app, client


def test_client_info_and_jellyfin_dates():
    info = client_info({"authorization": 'MediaBrowser Client="MEDU", Device="Bon%C3%AF PC", '
                                         'DeviceId="abc-1", Token="t"'})
    assert info == {"device_id": "abc-1", "name": "Bonï PC", "client": "MEDU"}
    assert client_info({"x-emby-token": "t"}) == {}
    expected = datetime(2026, 11, 19, 10, tzinfo=timezone.utc).timestamp() + 0.123456
    assert abs(jellyfin_time("2026-11-19T10:00:00.1234567Z") - expected) < 1e-6
    assert jellyfin_time("garbage") is None


async def test_reports_are_remembered_and_offline_devices_offer_resume(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        report = {"ItemId": "two", "PositionTicks": 42 * 10_000_000, "PlaySessionId": "s",
                  "PlaylistItemId": "p1",
                  "NowPlayingQueue": [{"Id": i, "PlaylistItemId": f"p{n}"}
                                      for n, i in enumerate(["one", "two", "three"])]}
        assert (await client.post("/Sessions/Playing", json=report,
                                  headers=auth("laptop"))).status_code == 204
        # A later progress report without a queue keeps the stored one.
        report = {"ItemId": "two", "PositionTicks": 50 * 10_000_000, "IsPaused": True}
        await client.post("/Sessions/Playing/Progress", json=report, headers=auth("laptop"))
        world.sessions = [
            session("s-desk", "desk", item="song", queue=["song", "next"]),
            session("s-web", "dashboard", remote=False),          # idle, not a player
            session("s-bob", "bobphone", user="bob", item="x"),   # someone else's
        ]
        data = (await client.get("/backend/v1/devices", headers=auth("desk"))).json()
        assert [d["device_id"] for d in data["devices"]] == ["desk", "laptop"]
        desk, laptop = data["devices"]
        assert desk["current"] and desk["online"] and desk["volume"] == 70
        assert desk["now_playing"]["track"]["name"] == "Song"
        assert desk["now_playing"]["queue_length"] == 2
        assert not laptop["online"] and not laptop["controllable"]
        assert laptop["resume"]["track"]["id"] == "two"
        assert laptop["resume"]["position_seconds"] == 50
        assert laptop["resume"]["queue_length"] == 3


async def test_starting_on_one_device_pauses_the_others(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [
            session("s-desk", "desk"),
            session("s-phone", "phone", item="a"),
            session("s-tv", "tv", item="b", paused=True),
            session("s-bob", "bobphone", user="bob", item="c"),
        ]
        await client.post("/Sessions/Playing", json={"ItemId": "one"}, headers=auth("desk"))
        assert world.commands == [("/Sessions/s-phone/Playing/Pause", {}, None)]
        # Ordinary progress does not pause anything again …
        world.commands.clear()
        progress = {"ItemId": "one", "PositionTicks": 10_000_000}
        await client.post("/Sessions/Playing/Progress", json=progress, headers=auth("desk"))
        assert world.commands == []
        # … but resuming after a pause does.
        await client.post("/Sessions/Playing/Progress", json={**progress, "IsPaused": True},
                          headers=auth("desk"))
        await client.post("/Sessions/Playing/Progress", json=progress, headers=auth("desk"))
        assert world.commands == [("/Sessions/s-phone/Playing/Pause", {}, None)]


async def test_exclusive_playback_can_be_turned_off(tmp_path):
    async with world_client(tmp_path, exclusive_playback=False) as (world, _, client):
        world.sessions = [session("s-phone", "phone", item="a")]
        await client.post("/Sessions/Playing", json={"ItemId": "one"}, headers=auth("desk"))
        assert world.commands == []


async def test_transfer_moves_queue_and_position_then_stops_the_source(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        queue = [f"t{i}" for i in range(300)]
        world.sessions = [
            session("s-phone", "phone", item="t50", queue=queue, position=90),
            session("s-desk", "desk"),
        ]
        response = await client.post("/backend/v1/devices/transfer", json={"to": "desk"},
                                     headers=auth("desk"))
        assert response.status_code == 200, response.text
        assert response.json()["from"] == "phone" and response.json()["item_id"] == "t50"
        (play_path, params, _), (stop_path, _, _) = world.commands
        assert play_path == "/Sessions/s-desk/Playing"
        assert stop_path == "/Sessions/s-phone/Playing/Stop"
        ids = params["itemIds"].split(",")
        assert len(ids) == 200 and ids[0] == "t40"           # 10 tracks of history kept
        assert ids[int(params["startIndex"])] == "t50"
        assert params["playCommand"] == "PlayNow" and params["startPositionTicks"] == "900000000"


async def test_transfer_resumes_an_offline_device_and_rejects_bad_targets(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        report = {"ItemId": "b", "PositionTicks": 30 * 10_000_000, "PlaylistItemId": "p1",
                  "NowPlayingQueue": [{"Id": "a", "PlaylistItemId": "p0"},
                                      {"Id": "b", "PlaylistItemId": "p1"}]}
        await client.post("/Sessions/Playing/Stopped", json=report, headers=auth("laptop"))
        world.sessions = [session("s-desk", "desk"), session("s-web", "web", remote=False)]
        body = (await client.post("/backend/v1/devices/transfer", json={"to": "desk"},
                                  headers=auth("desk"))).json()
        assert body["from"] == "laptop" and body["position_seconds"] == 30
        path, params, _ = world.commands[0]
        assert params["itemIds"] == "a,b" and params["startIndex"] == "1"
        assert len(world.commands) == 1                      # nothing online to stop
        for target, status in (("gone", 404), ("web", 409), ("laptop", 404)):
            response = await client.post("/backend/v1/devices/transfer",
                                         json={"to": target}, headers=auth("desk"))
            assert response.status_code == status, target
        response = await client.post("/backend/v1/devices/transfer",
                                     json={"to": "desk", "from": "desk"}, headers=auth("desk"))
        assert response.status_code == 409


async def test_commands_map_to_jellyfin_remote_control(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk", item="a")]
        for body in ({"action": "seek", "position_seconds": 12.5},
                     {"action": "volume", "volume": 40},
                     {"action": "next"},
                     {"action": "play", "item_ids": ["x", "y"], "start_index": 1}):
            response = await client.post("/backend/v1/devices/command",
                                         json={"device_id": "desk", **body},
                                         headers=auth("phone"))
            assert response.status_code == 200, response.text
        seek, volume, skip, play = world.commands
        assert seek[:2] == ("/Sessions/s-desk/Playing/Seek", {"seekPositionTicks": "125000000"})
        assert volume[0] == "/Sessions/s-desk/Command"
        assert volume[2] == {"Name": "SetVolume", "Arguments": {"Volume": "40"}}
        assert skip[0] == "/Sessions/s-desk/Playing/NextTrack"
        assert play[1] == {"playCommand": "PlayNow", "itemIds": "x,y", "startIndex": "1",
                           "startPositionTicks": "0"}
        for body, status in (({"action": "seek"}, 422), ({"action": "explode"}, 422),
                             ({"action": "play", "item_ids": ["x"], "start_index": 3}, 422)):
            response = await client.post("/backend/v1/devices/command",
                                         json={"device_id": "desk", **body},
                                         headers=auth("phone"))
            assert response.status_code == status, body
        response = await client.post("/backend/v1/devices/command",
                                     json={"device_id": "nope", "action": "pause"},
                                     headers=auth("phone"))
        assert response.status_code == 404


async def test_forgetting_history_forgets_devices(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        await client.post("/Sessions/Playing", json={"ItemId": "a"}, headers=auth("laptop"))
        assert app.state.devices.stored("alice")
        assert (await client.delete("/backend/v1/me/history",
                                    headers=auth("laptop"))).status_code == 204
        assert app.state.devices.stored("alice") == {}


# ------------------------------------------------------------------ one player per account

def playing(sid, device, item, paused=False, volume=None, muted=False):
    data = session(sid, device, item=item, paused=paused)
    data["PlayState"].pop("VolumeLevel")
    if volume is not None:
        data["PlayState"] |= {"VolumeLevel": volume, "IsMuted": muted}
    return data


async def listing(client, device="desk"):
    return (await client.get("/backend/v1/devices", headers=auth(device))).json()


async def test_the_playing_device_is_active_and_listed_first(tmp_path):
    async with world_client(tmp_path, exclusive_playback=False) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), playing("s-tv", "tv", "b", paused=True),
                          playing("s-phone", "phone", "a")]
        data = await listing(client)
        assert data["active_device_id"] == "phone"
        assert [d["device_id"] for d in data["devices"]][:2] == ["phone", "desk"]
        assert [d["active"] for d in data["devices"]] == [True, False, False]
        assert data["devices"][1]["current"]                  # existing fields unchanged
        # Playing beats paused even when the paused device reported more recently.
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "b", "IsPaused": True},
                          headers=auth("tv"))
        assert (await listing(client))["active_device_id"] == "phone"


async def test_the_most_recent_start_wins(tmp_path):
    async with world_client(tmp_path, exclusive_playback=False) as (world, _, client):
        # Seen by polling: the tv started after the phone.
        world.sessions = [playing("s-phone", "phone", "a")]
        assert (await listing(client))["active_device_id"] == "phone"
        world.sessions.append(playing("s-tv", "tv", "b"))
        assert (await listing(client))["active_device_id"] == "tv"
        # Reported through the gateway: the phone starts again, so it wins.
        await client.post("/Sessions/Playing", json={"ItemId": "c"}, headers=auth("phone"))
        world.sessions[0] = playing("s-phone", "phone", "c")
        assert (await listing(client))["active_device_id"] == "phone"
        # Plain progress from the tv is not a new start.
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "b"}, headers=auth("tv"))
        assert (await listing(client))["active_device_id"] == "phone"


async def test_a_paused_device_stays_active_for_thirty_minutes(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        world.sessions = [session("s-desk", "desk"), playing("s-tv", "tv", "b")]
        await client.post("/Sessions/Playing", json={"ItemId": "b"}, headers=auth("tv"))
        world.sessions[1] = playing("s-tv", "tv", "b", paused=True)
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "b", "IsPaused": True},
                          headers=auth("tv"))
        data = await listing(client)
        assert data["active_device_id"] == "tv" and data["devices"][0]["active"]
        # Paused progress reports keep coming but are not "playing".
        app.state.devices.memory["alice"]["tv"]["played"] -= 29 * 60
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "b", "IsPaused": True},
                          headers=auth("tv"))
        assert (await listing(client))["active_device_id"] == "tv"
        app.state.devices.memory["alice"]["tv"]["played"] -= 2 * 60
        data = await listing(client)
        assert data["active_device_id"] is None
        assert not any(d["active"] for d in data["devices"])
        # A paused device we never saw playing is not active either.
        world.sessions.append(playing("s-pc", "pc", "c", paused=True))
        assert (await listing(client))["active_device_id"] is None


async def test_offline_or_stopped_devices_are_not_active(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [playing("s-tv", "tv", "b")]
        assert (await listing(client))["active_device_id"] == "tv"
        world.sessions = [session("s-desk", "desk")]             # tv went offline
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "b"}, headers=auth("tv"))
        data = await listing(client)
        assert data["active_device_id"] is None
        assert {d["device_id"]: d["online"] for d in data["devices"]} == {"desk": True,
                                                                          "tv": False}
        world.sessions.append(session("s-tv", "tv"))            # back, but idle
        assert (await listing(client))["active_device_id"] is None
        world.sessions = []
        assert (await listing(client))["active_device_id"] is None


async def test_volume_is_remembered_across_pause_and_stop(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        report = {"ItemId": "a", "VolumeLevel": 35, "IsMuted": True}
        await client.post("/Sessions/Playing", json=report, headers=auth("desk"))
        world.sessions = [playing("s-desk", "desk", "a", paused=True)]   # no VolumeLevel
        desk = (await listing(client))["devices"][0]
        assert (desk["volume"], desk["muted"]) == (35, True)
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "a"}, headers=auth("desk"))
        world.sessions = [playing("s-desk", "desk", None)]
        desk = (await listing(client))["devices"][0]
        assert desk["now_playing"] is None and (desk["volume"], desk["muted"]) == (35, True)
        # Survives a restart (memory is rebuilt from the table) …
        app.state.devices.memory.clear()
        assert (await listing(client))["devices"][0]["volume"] == 35
        # … and Jellyfin's own PlayState wins while something plays.
        world.sessions = [playing("s-desk", "desk", "a", volume=80)]
        assert (await listing(client))["devices"][0]["volume"] == 80
        world.sessions = [playing("s-desk", "desk", None)]
        desk = (await listing(client))["devices"][0]
        assert (desk["volume"], desk["muted"]) == (80, False)


# ------------------------------------------------------------------ push socket

@contextmanager
def socket_world(tmp_path, **overrides):
    world = World()
    config = Settings(jellyfin_url="http://jellyfin.test",
                      database_path=tmp_path / "catalogue.sqlite3", **overrides)
    app = create_app(config, transport=httpx.MockTransport(world.handle))
    with TestClient(app) as client:
        hub = app.state.devices.hub
        hub.poll_interval, hub.debounce, hub.ping_interval = 0.2, 0.5, 1.5
        yield world, app, client


def test_socket_sends_a_snapshot_then_pushes_changes_debounced(tmp_path):
    with socket_world(tmp_path) as (world, app, client):
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone")]
        with client.websocket_connect("/backend/v1/devices/socket",
                                      headers=auth("phone")) as ws:
            first = ws.receive_json()
            assert first["type"] == "devices" and first["active_device_id"] is None
            get = client.get("/backend/v1/devices", headers=auth("phone")).json()
            assert {k: v for k, v in first.items() if k != "type"} == get
            # Two reports in a burst give one push with the final state.
            world.sessions[0] = playing("s-desk", "desk", "a", volume=50)
            client.post("/Sessions/Playing", json={"ItemId": "a", "VolumeLevel": 50},
                        headers=auth("desk"))
            world.sessions[0] = playing("s-desk", "desk", "a", volume=20)
            client.post("/Sessions/Playing/Progress", json={"ItemId": "a", "VolumeLevel": 20},
                        headers=auth("desk"))
            push = ws.receive_json()
            assert push["type"] == "devices" and push["active_device_id"] == "desk"
            assert push["devices"][0]["device_id"] == "desk"
            assert push["devices"][0]["volume"] == 20
            assert next(d for d in push["devices"] if d["device_id"] == "phone")["current"]
            # Nothing changed since (polling continues): the next message is a ping.
            assert ws.receive_json() == {"type": "ping"}
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
            # Sessions appearing outside the gateway are caught by polling.
            world.sessions.append(session("s-tv", "tv"))
            push = ws.receive_json()
            assert "tv" in [d["device_id"] for d in push["devices"]]
            # A seek is a change; time passing is not.
            world.sessions[0] = playing("s-desk", "desk", "a", volume=20)
            world.sessions[0]["PlayState"]["PositionTicks"] = 120 * 10_000_000
            client.post("/Sessions/Playing/Progress",
                        json={"ItemId": "a", "VolumeLevel": 20, "PositionTicks": 120 * 10_000_000},
                        headers=auth("desk"))
            push = ws.receive_json()
            assert 120 <= push["devices"][0]["now_playing"]["position_seconds"] < 121
        assert not app.state.devices.hub.listening


def test_socket_requires_auth_and_only_shows_your_devices(tmp_path):
    with socket_world(tmp_path) as (world, _, client):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/backend/v1/devices/socket") as ws:
                ws.receive_json()
        world.sessions = [session("s-desk", "desk"), session("s-bob", "bobphone", user="bob")]
        with client.websocket_connect("/backend/v1/devices/socket",
                                      headers=auth("bobphone", "bob-token")) as ws:
            assert [d["device_id"] for d in ws.receive_json()["devices"]] == ["bobphone"]
            world.sessions[0] = playing("s-desk", "desk", "a")
            client.post("/Sessions/Playing", json={"ItemId": "a"}, headers=auth("desk"))
            assert ws.receive_json() == {"type": "ping"}      # alice's change is not bob's


async def test_shuffle_and_repeat_commands_and_remembered_modes(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [playing("s-desk", "desk", "a")]
        for body in ({"action": "shuffle", "on": True}, {"action": "shuffle", "on": False},
                     {"action": "repeat", "mode": "one"}, {"action": "repeat", "mode": "off"}):
            response = await client.post("/backend/v1/devices/command",
                                         json={"device_id": "desk", **body},
                                         headers=auth("phone"))
            assert response.status_code == 200, response.text
        assert [c[2] for c in world.commands] == [
            {"Name": "SetShuffleQueue", "Arguments": {"ShuffleMode": "Shuffle"}},
            {"Name": "SetShuffleQueue", "Arguments": {"ShuffleMode": "Sorted"}},
            {"Name": "SetRepeatMode", "Arguments": {"RepeatMode": "RepeatOne"}},
            {"Name": "SetRepeatMode", "Arguments": {"RepeatMode": "RepeatNone"}}]
        for body in ({"action": "shuffle"}, {"action": "repeat"},
                     {"action": "repeat", "mode": "sometimes"}):
            response = await client.post("/backend/v1/devices/command",
                                         json={"device_id": "desk", **body},
                                         headers=auth("phone"))
            assert response.status_code == 422, body
        desk = (await listing(client))["devices"][0]
        assert (desk["shuffle"], desk["repeat"]) == (False, "off")     # unknown yet
        report = {"ItemId": "a", "ShuffleMode": "Shuffle", "RepeatMode": "RepeatAll"}
        await client.post("/Sessions/Playing/Progress", json=report, headers=auth("desk"))
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "a"}, headers=auth("desk"))
        world.sessions = [playing("s-desk", "desk", None)]
        desk = (await listing(client))["devices"][0]
        assert (desk["shuffle"], desk["repeat"]) == (True, "all")
        # Newer Jellyfin reports PlaybackOrder instead of ShuffleMode.
        await client.post("/Sessions/Playing/Progress",
                          json={"ItemId": "a", "PlaybackOrder": "Default"}, headers=auth("desk"))
        assert (await listing(client))["devices"][0]["shuffle"] is False


async def test_device_queue_comes_from_the_recorded_queue(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        queue = [f"t{i}" for i in range(40)] + ["hidden", "t40", "t3"]
        report = {"ItemId": "t25", "PlaylistItemId": "p25",
                  "NowPlayingQueue": [{"Id": i, "PlaylistItemId": f"p{n}"}
                                      for n, i in enumerate(queue)]}
        await client.post("/Sessions/Playing", json=report, headers=auth("desk"))
        world.sessions = [playing("s-desk", "desk", "t25")]
        # The device list knows the queue length even though Jellyfin drops the queue.
        assert (await listing(client))["devices"][0]["now_playing"]["queue_length"] == 43
        body = (await client.get("/backend/v1/devices/desk/queue",
                                 headers=auth("phone"))).json()
        assert body["device_id"] == "desk" and body["index"] == 10
        ids = [i["Id"] for i in body["items"]]
        assert ids[0] == "t15" and ids[10] == "t25"
        assert ids[-3:] == ["t39", "t40", "t3"]                 # order kept, missing skipped
        body = (await client.get("/backend/v1/devices/desk/queue?limit=5",
                                 headers=auth("phone"))).json()
        assert [i["Id"] for i in body["items"]] == ["t15", "t16", "t17", "t18", "t19"]
        assert body["index"] is None                            # current is outside the window
        # Near the start there is less history.
        await client.post("/Sessions/Playing", json={"ItemId": "t2", "PlaylistItemId": "p2"},
                          headers=auth("desk"))
        body = (await client.get("/backend/v1/devices/desk/queue",
                                 headers=auth("phone"))).json()
        assert body["index"] == 2 and body["items"][2]["Id"] == "t2"
        # A device without a recorded queue: its now-playing item, or 404.
        world.sessions.append(playing("s-tv", "tv", "x"))
        body = (await client.get("/backend/v1/devices/tv/queue", headers=auth("phone"))).json()
        assert body == {"device_id": "tv", "index": 0,
                        "items": [{"Id": "x", "Name": "X", "Artists": ["Band"]}],
                        "start": 0, "indexes": [0], "current": 0, "total": 1}
        response = await client.get("/backend/v1/devices/nope/queue", headers=auth("phone"))
        assert response.status_code == 404
        response = await client.get("/backend/v1/devices/bobphone/queue",
                                    headers=auth("bobphone", "bob-token"))
        assert response.status_code == 404                     # alice's rows are not bob's


def test_a_queue_change_is_pushed(tmp_path):
    with socket_world(tmp_path) as (world, _, client):
        def report(queue):
            return {"ItemId": "a", "PlaylistItemId": "p0",
                    "NowPlayingQueue": [{"Id": i, "PlaylistItemId": f"p{n}"}
                                        for n, i in enumerate(queue)]}
        client.post("/Sessions/Playing", json=report(["a", "b", "c"]), headers=auth("desk"))
        world.sessions = [playing("s-desk", "desk", "a")]
        with client.websocket_connect("/backend/v1/devices/socket",
                                      headers=auth("phone")) as ws:
            first = ws.receive_json()
            assert "_queues" not in first
            client.post("/Sessions/Playing/Progress", json=report(["a", "c", "b"]),
                        headers=auth("desk"))                      # same length, reordered
            push = ws.receive_json()
            assert push["type"] == "devices" and push["devices"][0]["device_id"] == "desk"


def test_track_art_prefers_the_tracks_own_cover():
    from medu_server.devices import image_id
    own = {"Id": "t", "AlbumId": "a", "ImageTags": {"Primary": "x"}, "AlbumPrimaryImageTag": "y"}
    assert image_id(own) == "t"
    assert image_id({"Id": "t", "AlbumId": "a", "ImageTags": {}, "AlbumPrimaryImageTag": "y"}) == "a"
    assert image_id({"Id": "t", "AlbumId": "a"}) == "t"


def test_image_tag_matches_image_id():
    from medu_server.devices import image_tag
    assert image_tag({"Id": "t", "AlbumId": "a", "ImageTags": {"Primary": "x"}, "AlbumPrimaryImageTag": "y"}) == "x"
    assert image_tag({"Id": "t", "AlbumId": "a", "ImageTags": {}, "AlbumPrimaryImageTag": "y"}) == "y"
    assert image_tag({"Id": "t", "AlbumId": "a"}) is None


# ------------------------------------------------------------------ account state (C+)

def queued(item, queue, **extra):
    index = queue.index(item)
    return {"ItemId": item, "PlaylistItemId": f"p{index}",
            "NowPlayingQueue": [{"Id": i, "PlaylistItemId": f"p{n}"}
                                for n, i in enumerate(queue)], **extra}


async def test_last_state_is_the_active_device_else_the_latest_remembered(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        assert (await listing(client))["last_state"] is None
        # The laptop played and went offline.
        await client.post("/Sessions/Playing/Stopped",
                          json=queued("b", ["a", "b", "c"], PositionTicks=30 * 10_000_000,
                                      ShuffleMode="Shuffle", RepeatMode="RepeatAll"),
                          headers=auth("laptop", name="Laptop"))
        world.sessions = [session("s-desk", "desk")]
        last = (await listing(client))["last_state"]
        updated = last.pop("updated")
        assert isinstance(updated, float)
        assert last == {"device_id": "laptop", "device_name": "Laptop",
                        "track": {"id": "b", "name": "B", "artists": ["Band"], "album": None,
                                  "album_id": None, "image_id": "b", "image_tag": None,
                                  "duration_seconds": None},
                        "position_seconds": 30, "paused": True, "queue_length": 3,
                        "fm": None, "shuffle": True, "repeat": "all"}
        # The tv plays: it is active, so it is the account's state.
        world.sessions.append(playing("s-tv", "tv", "x"))
        data = await listing(client)
        assert data["active_device_id"] == "tv"
        last = data["last_state"]
        assert (last["device_id"], last["track"]["id"], last["paused"]) == ("tv", "x", False)
        assert last["track"] == next(d for d in data["devices"]
                                     if d["device_id"] == "tv")["now_playing"]["track"]
        # The desk then stops while online: its remembered state is now the latest.
        world.sessions = [session("s-desk", "desk"), session("s-tv", "tv")]
        await client.post("/Sessions/Playing/Stopped",
                          json=queued("q", ["p", "q"], PositionTicks=12 * 10_000_000),
                          headers=auth("desk"))
        data = await listing(client)
        assert data["active_device_id"] is None
        last = data["last_state"]
        assert (last["device_id"], last["track"]["id"], last["position_seconds"],
                last["paused"], last["queue_length"]) == ("desk", "q", 12, True, 2)
        # Older than 7 days: not the account's state, and offline ones leave the list.
        with app.state.catalogue.db() as db:
            db.execute("UPDATE devices SET updated = updated - 8 * 86400")
        data = await listing(client)
        assert data["last_state"] is None
        assert "laptop" not in [d["device_id"] for d in data["devices"]]


async def test_transfer_without_from_resumes_last_state_even_from_a_stopped_device(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        queue = [f"t{i}" for i in range(5)]
        await client.post("/Sessions/Playing/Stopped",
                          json=queued("t3", queue, PositionTicks=40 * 10_000_000),
                          headers=auth("desk"))
        # An older offline state elsewhere must not win.
        await client.post("/Sessions/Playing/Stopped", json=queued("z", ["z"]),
                          headers=auth("laptop"))
        await client.post("/Sessions/Playing/Stopped",
                          json=queued("t3", queue, PositionTicks=40 * 10_000_000),
                          headers=auth("desk"))
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone")]
        last = (await listing(client, "phone"))["last_state"]
        assert last["device_id"] == "desk" and last["track"]["id"] == "t3"
        body = (await client.post("/backend/v1/devices/transfer", json={"to": "phone"},
                                  headers=auth("phone"))).json()
        assert (body["from"], body["item_id"], body["position_seconds"]) == ("desk", "t3", 40)
        assert len(world.commands) == 1                      # the desk isn't playing: no Stop
        path, params, _ = world.commands[0]
        assert path == "/Sessions/s-phone/Playing"
        assert params["itemIds"] == ",".join(queue) and params["startIndex"] == "3"
        assert params["startPositionTicks"] == "400000000"
        # Pressing play on the stopped device itself resumes its own state there (once the
        # move to the phone is over: the phone never played it).
        app.state.devices.moves.clear()
        world.commands.clear()
        body = (await client.post("/backend/v1/devices/transfer", json={"to": "desk"},
                                  headers=auth("desk"))).json()
        assert body["from"] == "desk" and body["item_id"] == "t3"
        assert [c[0] for c in world.commands] == ["/Sessions/s-desk/Playing"]
        # But not while it is the active device already (it reported playing it).
        world.sessions[0] = playing("s-desk", "desk", "t3")
        await client.post("/Sessions/Playing", json=queued("t3", queue), headers=auth("desk"))
        response = await client.post("/backend/v1/devices/transfer", json={"to": "desk"},
                                     headers=auth("desk"))
        assert response.status_code == 409


async def test_transfer_carries_shuffle_and_repeat(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        await client.post("/Sessions/Playing",
                          json=queued("a", ["a", "b"], ShuffleMode="Shuffle",
                                      RepeatMode="RepeatOne"), headers=auth("phone"))
        world.sessions = [playing("s-phone", "phone", "a"), session("s-desk", "desk")]
        world.commands.clear()
        response = await client.post("/backend/v1/devices/transfer", json={"to": "desk"},
                                     headers=auth("desk"))
        assert response.status_code == 200, response.text
        # The music first; then the old device stops while the modes go along (not after).
        sent = [(c[0], c[2]) for c in world.commands]
        assert sent[0] == ("/Sessions/s-desk/Playing", None)
        assert sorted(sent[1:], key=str) == sorted([
            ("/Sessions/s-desk/Command",
             {"Name": "SetShuffleQueue", "Arguments": {"ShuffleMode": "Shuffle"}}),
            ("/Sessions/s-desk/Command",
             {"Name": "SetRepeatMode", "Arguments": {"RepeatMode": "RepeatOne"}}),
            ("/Sessions/s-phone/Playing/Stop", None)], key=str)
        app.state.devices.moves.clear()   # The desk never reported playing it.
        # Default modes send nothing extra.
        await client.post("/Sessions/Playing/Progress",
                          json={"ItemId": "a", "ShuffleMode": "Sorted",
                                "RepeatMode": "RepeatNone"}, headers=auth("phone"))
        world.commands.clear()
        await client.post("/backend/v1/devices/transfer", json={"to": "desk", "from": "phone"},
                          headers=auth("desk"))
        assert [c[0] for c in world.commands] == ["/Sessions/s-desk/Playing",
                                                  "/Sessions/s-phone/Playing/Stop"]


async def test_transfer_survives_failing_mode_commands(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        await client.post("/Sessions/Playing", json=queued("a", ["a"], RepeatMode="RepeatAll"),
                          headers=auth("phone"))
        world.sessions = [playing("s-phone", "phone", "a"), session("s-desk", "desk")]
        world.failing = ("/Command",)
        response = await client.post("/backend/v1/devices/transfer", json={"to": "desk"},
                                     headers=auth("desk"))
        assert response.status_code == 200, response.text
        assert [c[0] for c in world.commands] == ["/Sessions/s-desk/Playing",
                                                  "/Sessions/s-phone/Playing/Stop"]


async def test_queue_jump_plays_the_recorded_queue_and_keeps_all_of_it(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        queue = [f"t{i}" for i in range(500)]
        await client.post("/Sessions/Playing", json=queued("t5", queue), headers=auth("desk"))
        world.sessions = [playing("s-desk", "desk", "t5")]
        body = (await client.get("/backend/v1/devices/desk/queue?limit=20",
                                 headers=auth("phone"))).json()
        assert (body["start"], body["current"], body["total"]) == (0, 5, 500)
        assert body["indexes"] == list(range(20))
        response = await client.post("/backend/v1/devices/command",
                                     json={"device_id": "desk", "action": "queue_jump",
                                           "index": 300}, headers=auth("phone"))
        assert response.status_code == 200, response.text
        path, params, _ = world.commands[-1]
        assert path == "/Sessions/s-desk/Playing" and params["playCommand"] == "PlayNow"
        ids = params["itemIds"].split(",")
        assert ids == queue[290:490] and ids[int(params["startIndex"])] == "t300"
        assert params["startPositionTicks"] == "0"
        # Right away the queue endpoint shows the jump …
        body = (await client.get("/backend/v1/devices/desk/queue?limit=20",
                                 headers=auth("phone"))).json()
        assert (body["start"], body["current"], body["total"]) == (290, 300, 500)
        assert body["items"][body["index"]]["Id"] == "t300"
        # … and when the device reports the 200-track window, the 500 are kept.
        await client.post("/Sessions/Playing", json=queued("t300", ids), headers=auth("desk"))
        row = app.state.devices.stored("alice")["desk"]
        assert row["queue"] == queue and row["queue_index"] == 300
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "t301"},
                          headers=auth("desk"))
        row = app.state.devices.stored("alice")["desk"]
        assert row["queue"] == queue and row["queue_index"] == 301
        # Something else played: that queue replaces it.
        await client.post("/Sessions/Playing", json=queued("n", ["m", "n"]), headers=auth("desk"))
        assert app.state.devices.stored("alice")["desk"]["queue"] == ["m", "n"]
        for index in (2, 99, None):
            response = await client.post("/backend/v1/devices/command",
                                         json={"device_id": "desk", "action": "queue_jump",
                                               **({} if index is None else {"index": index})},
                                         headers=auth("phone"))
            assert response.status_code == 422, index
        response = await client.post("/backend/v1/devices/command",
                                     json={"device_id": "desk", "action": "queue_jump",
                                           "index": -1}, headers=auth("phone"))
        assert response.status_code == 422


async def test_queue_follows_a_repeated_track_in_order(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        queue = ["a", "b", "a", "c"]
        await client.post("/Sessions/Playing", json={**queued("a", queue), "PlaylistItemId": "p2"},
                          headers=auth("desk"))
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "a"}, headers=auth("desk"))
        assert app.state.devices.stored("alice")["desk"]["queue_index"] == 2


async def test_forgetting_one_device(tmp_path):
    async with world_client(tmp_path) as (world, app, client):
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "a"},
                          headers=auth("laptop"))
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "b"}, headers=auth("desk"))
        world.sessions = [session("s-desk", "desk")]
        assert (await client.delete("/backend/v1/devices/desk",
                                    headers=auth("desk"))).status_code == 409
        assert (await client.delete("/backend/v1/devices/nope",
                                    headers=auth("desk"))).status_code == 404
        assert (await client.delete("/backend/v1/devices/laptop",
                                    headers=auth("bobphone", "bob-token"))).status_code == 404
        assert "laptop" in [d["device_id"] for d in (await listing(client))["devices"]]
        assert (await client.delete("/backend/v1/devices/laptop",
                                    headers=auth("desk"))).status_code == 204
        assert "laptop" not in app.state.devices.stored("alice")
        assert [d["device_id"] for d in (await listing(client))["devices"]] == ["desk"]
        assert (await client.delete("/backend/v1/devices/laptop",
                                    headers=auth("desk"))).status_code == 404


def test_socket_pushes_last_state_and_its_change_when_the_device_stops(tmp_path):
    with socket_world(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone")]
        with client.websocket_connect("/backend/v1/devices/socket",
                                      headers=auth("phone")) as ws:
            assert ws.receive_json()["last_state"] is None
            world.sessions[0] = playing("s-desk", "desk", "a")
            client.post("/Sessions/Playing", json=queued("a", ["a", "b"]), headers=auth("desk"))
            push = ws.receive_json()
            assert push["last_state"]["device_id"] == "desk"
            assert (push["last_state"]["track"]["id"], push["last_state"]["paused"]) == ("a", False)
            # Progress while playing is not a change.
            client.post("/Sessions/Playing/Progress",
                        json={"ItemId": "a", "PositionTicks": 20_000_000}, headers=auth("desk"))
            assert ws.receive_json() == {"type": "ping"}
            # The last device stops: nothing is active, but the account state remains.
            world.sessions[0] = session("s-desk", "desk")
            client.post("/Sessions/Playing/Stopped",
                        json={"ItemId": "a", "PositionTicks": 70 * 10_000_000},
                        headers=auth("desk"))
            push = ws.receive_json()
            assert push["active_device_id"] is None
            last = push["last_state"]
            assert (last["device_id"], last["track"]["id"], last["paused"],
                    last["position_seconds"], last["queue_length"]) == ("desk", "a", True, 70, 2)


def checked_in(data, seconds_ago):
    moment = datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc)
    data["LastPlaybackCheckIn"] = moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return data


async def test_position_is_one_clock_from_the_latest_report(tmp_path, monkeypatch):
    import medu_server.devices as devices_module
    clock = [1_000_000.0]
    monkeypatch.setattr(devices_module.time, "time", lambda: clock[0])
    async with world_client(tmp_path) as (world, _, client):
        seen = []

        async def poll():
            data = await listing(client)
            seen.append(data["devices"][0]["now_playing"]["position_seconds"])
            assert data["last_state"]["position_seconds"] == seen[-1]

        await client.post("/Sessions/Playing", json={"ItemId": "a", "PositionTicks": 80 * TICKS},
                          headers=auth("desk"))
        for step in range(6):
            # Jellyfin's view lags and its check-in time is off by seconds (as seen live):
            # its own extrapolation would step back and forth around ours.
            lagging = playing("s-desk", "desk", "a")
            lagging["PlayState"]["PositionTicks"] = int((80 + step * 4 - 6) * TICKS)
            world.sessions = [checked_in(lagging, -3 if step % 2 else 4)]
            clock[0] += 1.6
            await poll()
            clock[0] += 2.4
            await client.post("/Sessions/Playing/Progress",
                              json={"ItemId": "a", "PositionTicks": int((80 + (step + 1) * 4)
                                                                        * TICKS)},
                              headers=auth("desk"))
            await poll()
        assert seen == sorted(seen) and len(set(seen)) == len(seen)
        assert all(b - a < 5 for a, b in zip(seen, seen[1:]))
        # Paused: the clock stops.
        await client.post("/Sessions/Playing/Progress",
                          json={"ItemId": "a", "PositionTicks": 110 * TICKS, "IsPaused": True},
                          headers=auth("desk"))
        clock[0] += 20
        await poll()
        assert seen[-1] == 110
        # Only Jellyfin knows newer playback (reported elsewhere, 60 s later): it counts.
        clock[0] += 60
        world.sessions = [checked_in(playing("s-desk", "desk", "a", ), 0)]
        world.sessions[0]["PlayState"]["PositionTicks"] = 200 * TICKS
        await poll()
        assert seen[-1] == 200


def test_time_passing_on_the_report_clock_never_pushes(tmp_path):
    with socket_world(tmp_path) as (world, _, client):
        world.sessions = [checked_in(playing("s-desk", "desk", "a"), 0)]
        client.post("/Sessions/Playing", json={"ItemId": "a", "PositionTicks": 80 * TICKS},
                    headers=auth("desk"))
        with client.websocket_connect("/backend/v1/devices/socket",
                                      headers=auth("phone")) as ws:
            ws.receive_json()
            # Polls keep seeing a Jellyfin position 6 s behind, with a skewed check-in.
            world.sessions[0]["PlayState"]["PositionTicks"] = 74 * TICKS
            checked_in(world.sessions[0], -5)
            assert ws.receive_json() == {"type": "ping"}


async def test_party_events_are_logged_for_tracing_a_device_later(tmp_path, caplog):
    """Reports that change a state, exclusive pauses, transfers, commands and active-device
    changes each leave one `medu_server.party` line (the 2026-11-20 play/stop loop left none)."""
    caplog.set_level(logging.INFO, logger="medu_server.party")
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone", item="a")]
        await client.get("/backend/v1/devices", headers=auth("desk"))
        await client.post("/Sessions/Playing", json={"ItemId": "one"}, headers=auth("desk"))
        progress = {"ItemId": "one", "PositionTicks": 10_000_000}
        await client.post("/Sessions/Playing/Progress", json=progress, headers=auth("desk"))
        await client.post("/backend/v1/devices/command", json={"device_id": "phone", "action": "pause"},
                          headers=auth("desk"))
        await client.post("/backend/v1/devices/transfer", json={"to": "desk", "from": "phone"},
                          headers=auth("desk"))
        world.sessions = [session("s-desk", "desk", item="one")]
        await client.get("/backend/v1/devices", headers=auth("desk"))
    lines = [r.getMessage() for r in caplog.records if r.name == "medu_server.party"]
    text = "\n".join(lines)
    assert "report start from" in text and "playing item one" in text
    assert not any(line.startswith("report progress") for line in lines)   # nothing changed
    assert "exclusive playback: paused" in text and "(phone)" in text
    assert "command pause ->" in text and "(by desk)" in text
    assert "transfer phone ->" in text and "transfer: stopped" in text
    assert any(line.startswith("active device") and "desk" in line for line in lines)


async def test_a_device_on_an_fm_station_is_shown_live(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk", item="song")]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("desk"))
        data = (await client.get("/backend/v1/devices", headers=auth("phone"))).json()
        desk = next(d for d in data["devices"] if d["device_id"] == "desk")
        assert desk["now_playing"]["fm"] == {"id": "st1", "name": "Flash FM", "frequency": "97.9"}
        # An ordinary song after it: no longer live.
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "song"}, headers=auth("desk"))
        data = (await client.get("/backend/v1/devices", headers=auth("phone"))).json()
        desk = next(d for d in data["devices"] if d["device_id"] == "desk")
        assert desk["now_playing"]["fm"] is None


async def test_a_station_moves_to_another_device_as_a_station(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone", item="song")]
        sent = await client.post("/backend/v1/devices/command", headers=auth("phone"),
                                 json={"device_id": "desk", "action": "tune", "station_id": "st1"})
        assert sent.status_code == 200
        data = (await client.get("/backend/v1/devices", headers=auth("desk"))).json()
        desk = next(d for d in data["devices"] if d["device_id"] == "desk")
        assert desk["tune"]["station_id"] == "st1" and desk["tune"]["request"]
        phone = next(d for d in data["devices"] if d["device_id"] == "phone")
        assert phone["tune"] is None
        missing = await client.post("/backend/v1/devices/command", headers=auth("phone"),
                                    json={"device_id": "desk", "action": "tune"})
        assert missing.status_code == 422


async def test_moving_a_station_tunes_the_other_device_in(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone", item="song")]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("phone"))
        world.commands.clear()
        moved = await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                                  json={"to": "desk", "from": "phone"})
        assert moved.status_code == 200 and moved.json()["station_id"] == "st1"
        # The song itself is never sent to the desk; the phone is stopped.
        assert not any("/Playing" in c[0] and "s-desk" in c[0] for c in world.commands)
        assert ("/Sessions/s-phone/Playing/Stop", {}, None) in world.commands
        data = (await client.get("/backend/v1/devices", headers=auth("desk"))).json()
        desk = next(d for d in data["devices"] if d["device_id"] == "desk")
        assert desk["tune"]["station_id"] == "st1"


async def test_a_station_stays_a_station_while_its_device_is_away(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone", item="song")]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        tuned = {"id": "st1", "name": "Flash FM", "frequency": "97.9"}
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("phone"))
        # Its connection goes: what it has to come back to is the station, not the song.
        world.sessions = [session("s-desk", "desk")]
        data = (await client.get("/backend/v1/devices", headers=auth("desk"))).json()
        phone = next(d for d in data["devices"] if d["device_id"] == "phone")
        assert phone["resume"]["fm"] == tuned
        assert data["last_state"]["fm"] == tuned
        # Back, with nothing on its player (the app was closed meanwhile, say): still the station.
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "song"},
                          headers=auth("phone"))
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone")]
        data = (await client.get("/backend/v1/devices", headers=auth("phone"))).json()
        phone = next(d for d in data["devices"] if d["device_id"] == "phone")
        assert phone["resume"]["fm"] == tuned and data["last_state"]["fm"] == tuned
        # Taking it up again there tunes in; the song is never sent as a song.
        world.commands.clear()
        moved = await client.post("/backend/v1/devices/transfer", headers=auth("phone"),
                                  json={"to": "phone"})
        assert moved.status_code == 200 and moved.json()["station_id"] == "st1"
        assert not any("/Playing" in c[0] for c in world.commands)
        data = (await client.get("/backend/v1/devices", headers=auth("phone"))).json()
        phone = next(d for d in data["devices"] if d["device_id"] == "phone")
        assert phone["tune"]["station_id"] == "st1"
        # Something else played there: no longer a station.
        await client.post("/Sessions/Playing", json={"ItemId": "other"}, headers=auth("phone"))
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone")]
        data = (await client.get("/backend/v1/devices", headers=auth("phone"))).json()
        phone = next(d for d in data["devices"] if d["device_id"] == "phone")
        assert phone["resume"]["fm"] is None


async def test_changing_what_it_plays_does_not_hand_the_music_to_a_paused_device(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        # The desk is paused on something it played a little while ago; the phone plays.
        world.sessions = [session("s-desk", "desk", item="old", paused=True),
                          session("s-phone", "phone", item="one")]
        await client.post("/Sessions/Playing", json={"ItemId": "old"}, headers=auth("desk"))
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "old", "IsPaused": True},
                          headers=auth("desk"))
        await client.post("/Sessions/Playing", json={"ItemId": "one"}, headers=auth("phone"))
        data = (await client.get("/backend/v1/devices", headers=auth("phone"))).json()
        assert data["active_device_id"] == "phone"
        # The phone changes station: it stops one item, and starts the next a moment later.
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "one"},
                          headers=auth("phone"))
        world.sessions = [session("s-desk", "desk", item="old", paused=True),
                          session("s-phone", "phone")]
        data = (await client.get("/backend/v1/devices", headers=auth("desk"))).json()
        assert data["active_device_id"] == "phone"   # not the desk, in the gap


async def test_a_device_renamed_in_its_app_shows_its_new_name(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        # Jellyfin still has the name the device signed in with.
        world.sessions = [session("s-desk", "desk", item="one")]
        data = (await client.get("/backend/v1/devices",
                                 headers=auth("desk", name="Study"))).json()
        assert [d["name"] for d in data["devices"]] == ["Study"]


# ------------------------------------------------------------------ switching, as it really goes
# From the live log: Jellyfin took 9 s to pass a 200-track queue on (2026-12-17 12:53), the user
# pressed again meanwhile, the song restarted from an older place, and the two devices paused
# each other.

async def test_a_second_press_while_jellyfin_is_slow_joins_the_first_move(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        queue = [f"t{i}" for i in range(300)]
        world.sessions = [playing("s-phone", "phone", "t50"), session("s-desk", "desk")]
        await client.post("/Sessions/Playing", json=queued("t50", queue), headers=auth("phone"))
        world.commands.clear()
        world.slow["/Sessions/s-desk/Playing"] = 0.5
        first, again, from_desk = await asyncio.gather(
            client.post("/backend/v1/devices/transfer", json={"to": "desk"}, headers=auth("phone")),
            client.post("/backend/v1/devices/transfer", json={"to": "desk"}, headers=auth("phone")),
            client.post("/backend/v1/devices/transfer", json={"to": "desk", "from": "phone"},
                        headers=auth("desk")))
        assert [r.status_code for r in (first, again, from_desk)] == [200, 200, 200]
        assert first.json() == again.json() == from_desk.json()
        sent = [c[0] for c in world.commands]
        assert sent.count("/Sessions/s-desk/Playing") == 1, sent
        assert sent.count("/Sessions/s-phone/Playing/Stop") == 1, sent


async def test_until_the_device_plays_it_the_list_shows_the_moved_music_there(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        queue = ["t0", "t1", "t2"]
        # The desk is paused on what it played before; the phone plays t1 at 50 s.
        world.sessions = [playing("s-phone", "phone", "t1"),
                          session("s-desk", "desk", item="old", paused=True)]
        await client.post("/Sessions/Playing", json=queued("old", ["old"], IsPaused=True),
                          headers=auth("desk"))
        await client.post("/Sessions/Playing", json=queued("t1", queue, PositionTicks=50 * TICKS),
                          headers=auth("phone"))
        response = await client.post("/backend/v1/devices/transfer", json={"to": "desk"},
                                     headers=auth("phone"))
        assert response.status_code == 200
        # The phone has stopped; the desk hasn't started yet (Jellyfin, or the desk, is slow).
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "t1"}, headers=auth("phone"))
        world.sessions = [session("s-phone", "phone"),
                          session("s-desk", "desk", item="old", paused=True)]
        data = await listing(client, "phone")
        desk = next(d for d in data["devices"] if d["device_id"] == "desk")
        assert data["active_device_id"] == "desk"
        assert desk["switching"] is True
        assert desk["now_playing"]["track"]["id"] == "t1" and not desk["now_playing"]["paused"]
        assert desk["now_playing"]["position_seconds"] >= 50
        assert data["last_state"]["track"]["id"] == "t1"
        # Pressing again is not "already there" (409): it joins the move.
        again = await client.post("/backend/v1/devices/transfer", json={"to": "desk"},
                                  headers=auth("phone"))
        assert again.status_code == 200 and again.json()["item_id"] == "t1"
        # Once the desk plays it, its own reports count again.
        world.sessions = [session("s-phone", "phone"), playing("s-desk", "desk", "t1")]
        await client.post("/Sessions/Playing", json=queued("t1", queue), headers=auth("desk"))
        desk = next(d for d in (await listing(client))["devices"] if d["device_id"] == "desk")
        assert "switching" not in desk


async def test_a_late_report_from_the_old_device_does_not_pause_the_new_one(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [playing("s-phone", "phone", "a"), session("s-desk", "desk")]
        await client.post("/Sessions/Playing", json=queued("a", ["a"]), headers=auth("phone"))
        await client.post("/backend/v1/devices/transfer", json={"to": "desk"}, headers=auth("desk"))
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "a"}, headers=auth("phone"))
        world.sessions = [playing("s-phone", "phone", "a"), session("s-desk", "desk", item="a")]
        world.commands.clear()
        # A "playing" progress the phone sent before its Stop, handled after it.
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "a"}, headers=auth("phone"))
        assert not any("s-desk" in c[0] for c in world.commands), world.commands


async def test_two_devices_starting_together_do_not_pause_each_other(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [playing("s-phone", "phone", "a"), playing("s-desk", "desk", "a")]
        await asyncio.gather(
            client.post("/Sessions/Playing", json={"ItemId": "a"}, headers=auth("phone")),
            client.post("/Sessions/Playing", json={"ItemId": "a"}, headers=auth("desk")))
        paused = [c[0] for c in world.commands if c[0].endswith("/Pause")]
        assert len(paused) == 1, paused   # The one that started first; the other plays on.


async def test_two_jellyfin_sessions_for_one_device_count_as_one(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        def at(s, when):
            s["LastActivityDate"] = when
            return s
        seen = set()
        for n in range(4):
            world.sessions = [
                at(playing("d1", "desk", "a"), f"2026-12-16T21:17:{20 + n:02d}.0000000Z"),
                at(session("d2", "desk"), f"2026-12-16T21:17:{21 + n:02d}.0000000Z"),
                at(session("m1", "moto", item="b", paused=True), "2026-12-16T21:17:19.0000000Z"),
                at(session("m2", "moto"), f"2026-12-16T21:17:{22 + n:02d}.0000000Z")]
            data = await listing(client)
            assert [d["device_id"] for d in data["devices"]].count("desk") == 1
            seen.add(data["active_device_id"])
        assert seen == {"desk"}


async def test_moving_back_before_the_device_has_started_moves_the_same_music(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        queue = ["t0", "t1", "t2"]
        world.sessions = [playing("s-phone", "phone", "t1"),
                          session("s-desk", "desk", item="old", paused=True)]
        await client.post("/Sessions/Playing", json=queued("t1", queue, PositionTicks=50 * TICKS),
                          headers=auth("phone"))
        await client.post("/backend/v1/devices/transfer", json={"to": "desk"}, headers=auth("phone"))
        world.commands.clear()
        # Changed their mind: back to the phone, from the desk, before the desk played a note.
        body = (await client.post("/backend/v1/devices/transfer",
                                  json={"to": "phone", "from": "desk"}, headers=auth("phone"))).json()
        assert body["item_id"] == "t1" and body["position_seconds"] >= 50   # never "old"
        path, params, _ = world.commands[0]
        assert path == "/Sessions/s-phone/Playing" and params["itemIds"] == "t0,t1,t2"


async def test_a_device_paused_on_the_same_song_is_not_where_the_music_is(tmp_path):
    # 2026-12-17 13:32: the phone had the same song paused at 33 s; the music moved there at
    # 44 s, the phone hadn't started yet, and moving back took 33 s: 11 s went missing.
    async with world_client(tmp_path) as (world, _, client):
        queue = ["a", "b"]
        world.sessions = [playing("s-desk", "desk", "a"),
                          session("s-phone", "phone", item="a", paused=True, position=33)]
        await client.post("/Sessions/Playing/Stopped", json=queued("a", queue, PositionTicks=33 * TICKS),
                          headers=auth("phone"))
        await client.post("/Sessions/Playing", json=queued("a", queue, PositionTicks=44 * TICKS),
                          headers=auth("desk"))
        await client.post("/backend/v1/devices/transfer", json={"to": "phone"}, headers=auth("desk"))
        phone = next(d for d in (await listing(client))["devices"] if d["device_id"] == "phone")
        assert phone["now_playing"]["position_seconds"] >= 44 and not phone["now_playing"]["paused"]
        body = (await client.post("/backend/v1/devices/transfer", json={"to": "desk", "from": "phone"},
                                  headers=auth("desk"))).json()
        assert body["item_id"] == "a" and body["position_seconds"] >= 44


async def test_picked_and_picked_away_at_once_the_music_plays_where_it_was_picked_last(tmp_path):
    # 2026-12-17 17:43:19: the desk moved the music to the moto and back 0.3 s later. The moto
    # had not said it had the song yet, so it was not stopped; it started a moment later and
    # paused the desk: the music ended up on the device that was picked away from.
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [playing("s-desk", "desk", "a"), session("s-moto", "moto")]
        await client.post("/Sessions/Playing", json=queued("a", ["a"]), headers=auth("desk"))
        await client.post("/backend/v1/devices/transfer", json={"to": "moto"}, headers=auth("desk"))
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "a"}, headers=auth("desk"))
        world.sessions = [session("s-desk", "desk"), session("s-moto", "moto")]
        world.commands.clear()
        await client.post("/backend/v1/devices/transfer", json={"to": "desk", "from": "moto"},
                          headers=auth("desk"))
        assert ("/Sessions/s-moto/Playing/Stop" in [c[0] for c in world.commands]), world.commands
        await client.post("/Sessions/Playing", json=queued("a", ["a"]), headers=auth("desk"))
        world.sessions = [playing("s-desk", "desk", "a"), playing("s-moto", "moto", "a")]
        world.commands.clear()
        # The moto's start, from the first move, comes in after the music went back.
        await client.post("/Sessions/Playing", json=queued("a", ["a"]), headers=auth("moto"))
        paths = [c[0] for c in world.commands]
        assert "/Sessions/s-desk/Playing/Pause" not in paths, paths
        assert "/Sessions/s-moto/Playing/Stop" in paths, paths
        data = await listing(client)
        assert data["active_device_id"] == "desk"


async def test_the_song_that_plays_moves_even_when_jellyfin_kept_an_older_queue(tmp_path):
    # 2026-12-17 17:58:41: the desk played "Da Funk" (sent to it alone); Jellyfin still had the
    # desk's earlier queue, whose first entry has the same entry id the desk now reported.
    async with world_client(tmp_path) as (world, _, client):
        desk = playing("s-desk", "desk", "funk")
        desk["NowPlayingQueue"] = [{"Id": "party", "PlaylistItemId": "q0"},
                                   {"Id": "good", "PlaylistItemId": "q1"}]
        desk["PlaylistItemId"] = "q0"
        world.sessions = [desk, session("s-moto", "moto")]
        await client.post("/Sessions/Playing/Progress", json={"ItemId": "funk", "PlaylistItemId": "q0"},
                          headers=auth("desk"))
        body = (await client.post("/backend/v1/devices/transfer", json={"to": "moto", "from": "desk"},
                                  headers=auth("desk"))).json()
        assert body["item_id"] == "funk", body


async def test_a_song_played_right_after_a_station_moved_there_is_what_plays(tmp_path):
    # 2026-12-17 18:04:15: the station moved to the moto and a song was played there 0.5 s
    # later; the moto then tuned in to the station (still asked of it) over the song.
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone", item="song")]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("phone"))
        await client.post("/backend/v1/devices/transfer", headers=auth("phone"),
                          json={"to": "desk", "from": "phone"})
        played = await client.post("/backend/v1/devices/command", headers=auth("phone"),
                                   json={"device_id": "desk", "action": "play", "item_ids": ["other"]})
        assert played.status_code == 200, played.text
        data = (await client.get("/backend/v1/devices", headers=auth("desk"))).json()
        desk = next(d for d in data["devices"] if d["device_id"] == "desk")
        assert desk["tune"] is None


async def test_a_song_started_on_a_device_after_a_station_moved_there_calls_the_station_off(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-phone", "phone", item="song")]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("phone"))
        await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                          json={"to": "desk", "from": "phone"})
        # Played a song on the desk itself, before it had read the station request.
        await client.post("/Sessions/Playing", json={"ItemId": "other"}, headers=auth("desk"))
        data = (await client.get("/backend/v1/devices", headers=auth("desk"))).json()
        desk = next(d for d in data["devices"] if d["device_id"] == "desk")
        assert desk["tune"] is None


async def test_a_station_asked_of_a_device_that_has_not_tuned_in_yet_is_what_moves_on(tmp_path):
    # 2026-12-17 19:06:23: music moved to the moto, a station was put on there 0.3 s later,
    # and the music moved back 1.2 s after that, before the moto had tuned in: the song came back.
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [playing("s-moto", "moto", "song"), session("s-desk", "desk")]
        await client.post("/Sessions/Playing", json={"ItemId": "song"}, headers=auth("moto"))
        await client.post("/backend/v1/devices/command", headers=auth("desk"),
                          json={"device_id": "moto", "action": "tune", "station_id": "st1"})
        world.commands.clear()
        moved = (await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                                   json={"to": "desk", "from": "moto"})).json()
        assert moved["station_id"] == "st1", moved
        assert not any(c[0] == "/Sessions/s-desk/Playing" for c in world.commands)
        data = (await client.get("/backend/v1/devices", headers=auth("desk"))).json()
        tunes = {d["device_id"]: (d["tune"] or {}).get("station_id") for d in data["devices"]}
        assert tunes == {"desk": "st1", "moto": None}, tunes


async def test_music_played_on_the_device_a_station_just_left_plays_there(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-moto", "moto", item="song"), session("s-desk", "desk")]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("moto"))
        await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                          json={"to": "desk", "from": "moto"})
        await client.post("/backend/v1/devices/command", headers=auth("desk"),
                          json={"device_id": "moto", "action": "play", "item_ids": ["wav"]})
        world.sessions = [playing("s-moto", "moto", "wav"), session("s-desk", "desk")]
        world.commands.clear()
        await client.post("/Sessions/Playing", json={"ItemId": "wav"}, headers=auth("moto"))
        assert "/Sessions/s-moto/Playing/Stop" not in [c[0] for c in world.commands], world.commands


async def test_a_song_just_sent_to_a_device_is_what_moves_on_from_it(tmp_path):
    # 2026-12-17 19:24:12: a song was played on the moto from the desk, and the desk was
    # picked 0.3 s later, before the moto had started it: the moto's song before it came back.
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [playing("s-moto", "moto", "old"), session("s-desk", "desk")]
        await client.post("/Sessions/Playing", json=queued("old", ["old"]), headers=auth("moto"))
        await client.post("/backend/v1/devices/command", headers=auth("desk"),
                          json={"device_id": "moto", "action": "play", "item_ids": ["new", "after"]})
        data = (await client.get("/backend/v1/devices", headers=auth("desk"))).json()
        moto = next(d for d in data["devices"] if d["device_id"] == "moto")
        assert moto["now_playing"]["track"]["id"] == "new"
        world.commands.clear()
        moved = (await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                                   json={"to": "desk", "from": "moto"})).json()
        assert moved["item_id"] == "new", moved


async def test_paused_on_its_way_the_station_still_arrives_and_paused(tmp_path):
    # 2026-12-17 20:18: pausing while the moto tuned in did nothing, or lost the station.
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-moto", "moto", item="old", paused=True)]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("desk"))
        await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                          json={"to": "moto", "from": "desk"})

        async def tune_after(action):
            await client.post("/backend/v1/devices/command", headers=auth("desk"),
                              json={"device_id": "moto", "action": action})
            data = await listing(client)
            return next(d for d in data["devices"] if d["device_id"] == "moto")["tune"]
        first = await tune_after("pause")
        assert first["station_id"] == "st1" and first["paused"] is True
        again = await tune_after("resume")
        assert again["paused"] is False and again["request"] == first["request"]


async def test_paused_on_its_way_the_song_is_shown_there_paused_where_it_left_off(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [playing("s-desk", "desk", "a"), session("s-moto", "moto", item="old", paused=True)]
        await client.post("/Sessions/Playing", json=queued("a", ["a"], PositionTicks=50 * TICKS),
                          headers=auth("desk"))
        await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                          json={"to": "moto", "from": "desk"})
        await client.post("/backend/v1/devices/command", headers=auth("desk"),
                          json={"device_id": "moto", "action": "pause"})

        async def moto():
            return next(d for d in (await listing(client))["devices"] if d["device_id"] == "moto")
        now = (await moto())["now_playing"]
        assert now["track"]["id"] == "a" and now["paused"] and 50 <= now["position_seconds"] < 52
        world.sessions = [session("s-desk", "desk"), session("s-moto", "moto", item="a", paused=True)]
        await client.post("/Sessions/Playing", json=queued("a", ["a"], IsPaused=True), headers=auth("moto"))
        assert not (await moto()).get("switching")


async def test_a_station_moves_on_from_a_device_that_left_it_a_moment_ago(tmp_path):
    # 2026-12-17 21:07:48, PC, moto, PC picked quickly: the moto had just been stopped, with the
    # station still noted there, and the last pick was refused ("Nothing is playing").
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-moto", "moto")]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("moto"))
        await client.post("/Sessions/Playing/Stopped", json={"ItemId": "song"}, headers=auth("moto"))
        for to, source in (("desk", "moto"), ("moto", "desk"), ("desk", "moto")):
            moved = await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                                      json={"to": to, "from": source})
            assert moved.status_code == 200, (to, moved.text)
            assert moved.json()["station_id"] == "st1"
        devices = {d["device_id"]: d for d in (await listing(client))["devices"]}
        assert devices["desk"]["tune"] and not devices["moto"].get("tune")


async def test_a_song_put_on_a_device_moves_on_not_the_station_it_is_leaving(tmp_path):
    # 2026-12-17 21:14:35: a song played on the moto, then the PC picked: the radio came here.
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), playing("s-moto", "moto", "song")]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        for body in ({"action": "tune", "station_id": "st1"}, {"action": "play", "item_ids": ["a"]}):
            await client.post("/backend/v1/devices/command", headers=auth("desk"),
                              json={"device_id": "moto", **body})
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("moto"))
        moved = (await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                                   json={"to": "desk", "from": "moto"})).json()
        assert moved["item_id"] == "a" and not moved.get("station_id")


async def test_a_late_start_of_the_song_a_station_replaced_does_not_call_the_station_off(tmp_path):
    # 2026-12-17 21:51:49: a song, then 0.25 s later the radio, put on the moto. The song's start,
    # reported after the station was asked for, cancelled the station.
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-moto", "moto")]
        for body in ({"action": "play", "item_ids": ["a"]}, {"action": "tune", "station_id": "st1"}):
            sent = await client.post("/backend/v1/devices/command", headers=auth("desk"),
                                     json={"device_id": "moto", **body})
            assert sent.status_code == 200, sent.text

        async def tune():
            return next(d for d in (await listing(client))["devices"] if d["device_id"] == "moto")["tune"]
        await client.post("/Sessions/Playing", json={"ItemId": "a"}, headers=auth("moto"))
        assert (await tune())["station_id"] == "st1"
        # Any other song started there is the listener's own, and the station gives way.
        await client.post("/Sessions/Playing", json={"ItemId": "b"}, headers=auth("moto"))
        assert await tune() is None


async def test_the_studios_request_is_marked_and_never_replaces_the_listeners(tmp_path):
    # 2026-12-17 23:30:04: a station paused on the moto, asked for again, stayed paused: the
    # request looked the same as the studio's "read the schedule again".
    async with world_client(tmp_path) as (world, app, client):
        world.sessions = [session("s-desk", "desk"), session("s-moto", "moto")]
        station = {"Id": "st1", "Name": "Flash FM", "Frequency": "97.9"}
        await client.post("/Sessions/Playing", json={"ItemId": "song", "MeduFm": station},
                          headers=auth("moto"))

        async def tune():
            return next(d for d in (await listing(client))["devices"] if d["device_id"] == "moto")["tune"]
        assert app.state.devices.retune("st1") == 1
        assert (await tune())["reread"] is True
        await client.post("/backend/v1/devices/command", headers=auth("desk"),
                          json={"device_id": "moto", "action": "tune", "station_id": "st1"})
        asked = await tune()
        assert not asked.get("reread")
        assert app.state.devices.retune("st1") == 0
        assert (await tune())["request"] == asked["request"]


async def test_a_song_started_on_the_device_itself_ends_a_move_to_it(tmp_path):
    # 2026-12-18 01:09:21: the PC picked, then another song played there 0.2 s later: it played
    # that song, while the server kept showing (and then moved on) the one that had been coming.
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), playing("s-moto", "moto", "a")]
        await client.post("/Sessions/Playing", json=queued("a", ["a"]), headers=auth("moto"))
        await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                          json={"to": "desk", "from": "moto"})
        world.sessions = [playing("s-desk", "desk", "b"), session("s-moto", "moto")]
        await client.post("/Sessions/Playing", json=queued("b", ["b"]), headers=auth("desk"))
        desk = next(d for d in (await listing(client))["devices"] if d["device_id"] == "desk")
        assert desk["now_playing"]["track"]["id"] == "b" and not desk.get("switching")
        moved = (await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                                   json={"to": "moto", "from": "desk"})).json()
        assert moved["item_id"] == "b"


async def test_a_late_start_of_the_song_before_does_not_end_the_next_ones_move(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), session("s-moto", "moto")]
        for item in ("a", "b"):
            await client.post("/backend/v1/devices/command", headers=auth("desk"),
                              json={"device_id": "moto", "action": "play", "item_ids": [item]})
        await client.post("/Sessions/Playing", json=queued("a", ["a"]), headers=auth("moto"))
        moved = (await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                                   json={"to": "desk", "from": "moto"})).json()
        assert moved["item_id"] == "b"


async def test_a_station_tuned_in_to_on_the_device_itself_ends_a_move_to_it(tmp_path):
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [session("s-desk", "desk"), playing("s-moto", "moto", "a")]
        await client.post("/Sessions/Playing", json=queued("a", ["a"]), headers=auth("moto"))
        await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                          json={"to": "desk", "from": "moto"})
        world.sessions = [playing("s-desk", "desk", "song"), session("s-moto", "moto")]
        await client.post("/Sessions/Playing", headers=auth("desk"), json={
            "ItemId": "song", "MeduFm": {"Id": "st2", "Name": "Wave", "Frequency": "88.1"}})
        moved = (await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                                   json={"to": "moto", "from": "desk"})).json()
        assert moved["station_id"] == "st2"


async def test_music_a_device_never_starts_goes_back_where_it_came_from(tmp_path, monkeypatch):
    # 2026-12-18 12:24:24: the phone had just lost its network and Jellyfin still listed it. The
    # music went there and played nowhere.
    import medu_server.devices as devices_module
    monkeypatch.setattr(devices_module, "UNANSWERED_SECONDS", 0.2)
    async with world_client(tmp_path) as (world, _, client):
        async def move():
            await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                              json={"to": "moto", "from": "desk"})
            world.commands.clear()

        def sent_to_desk():
            return [c for c in world.commands if c[0] == "/Sessions/s-desk/Playing"]

        world.sessions = [playing("s-desk", "desk", "a"), session("s-moto", "moto")]
        report = queued("a", ["a", "b"], PositionTicks=30 * 10_000_000)
        await client.post("/Sessions/Playing", json=report, headers=auth("desk"))
        await move()
        await asyncio.sleep(0.5)
        assert len(sent_to_desk()) == 1
        assert 29 <= int(sent_to_desk()[0][1]["startPositionTicks"]) / 10_000_000 <= 30.5
        await asyncio.sleep(0.4)
        assert len(world.commands) <= 2 and len(sent_to_desk()) == 1   # Once.

        # Started there in time, or paused on its way: it stays.
        await client.post("/Sessions/Playing", json=report, headers=auth("desk"))
        await move()
        await client.post("/Sessions/Playing", json=report, headers=auth("moto"))
        await asyncio.sleep(0.4)
        assert sent_to_desk() == []


async def test_a_station_a_device_never_tunes_in_to_goes_back(tmp_path, monkeypatch):
    import medu_server.devices as devices_module
    monkeypatch.setattr(devices_module, "UNANSWERED_SECONDS", 0.2)
    async with world_client(tmp_path) as (world, _, client):
        world.sessions = [playing("s-desk", "desk", "song"), session("s-moto", "moto")]
        await client.post("/Sessions/Playing", headers=auth("desk"), json={
            "ItemId": "song", "MeduFm": {"Id": "st1", "Name": "Wave", "Frequency": "88.1"}})
        await client.post("/backend/v1/devices/transfer", headers=auth("desk"),
                          json={"to": "moto", "from": "desk"})
        await asyncio.sleep(0.5)
        devices = {d["device_id"]: d for d in (await listing(client))["devices"]}
        assert devices["desk"]["tune"]["station_id"] == "st1" and not devices["moto"].get("tune")
