from contextlib import contextmanager

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from medu_server.app import create_app
from medu_server.config import Settings
from tests.test_fm import ADMIN, OnAir

SOCKET = "/backend/v1/dashboard/socket"


class Dashboard(OnAir):
    """Stations, AudioMuse, and no devices online."""

    async def handle(self, request):
        if request.url.path == "/Sessions":
            return httpx.Response(200, json=[])
        return await super().handle(request)


@contextmanager
def dashboard_world(tmp_path):
    world = Dashboard()
    config = Settings(jellyfin_url="http://jellyfin.test",
                      database_path=tmp_path / "catalogue.sqlite3",
                      audiomuse_url="http://muse.test", audiomuse_token="backend-only-secret",
                      audiomuse_server="home-jellyfin")
    app = create_app(config, transport=httpx.MockTransport(world.handle))
    with TestClient(app) as client:
        board = app.state.dashboard
        board.tick, board.ping_interval = 0.05, 0.5
        board.remote_busy = board.remote_idle = 3600  # AudioMuse is read once
        app.state.devices.hub.poll_interval = 0.2
        yield world, app, client


def until(ws, *kinds):
    """The next message of each of these kinds, failing on anything else but pings."""
    got = {}
    while set(kinds) - set(got):
        message = ws.receive_json()
        assert message["type"] in set(kinds) | {"ping"}, message
        if message["type"] != "ping":
            assert message["type"] not in got, f"{message['type']} sent twice"
            got[message["type"]] = message["data"]
    return got


def test_dashboard_socket_pushes_each_view_once_then_only_changes(tmp_path):
    with dashboard_world(tmp_path) as (world, app, client):
        # Signed in, or nothing.
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(SOCKET) as ws:
                ws.receive_json()
        station = client.post("/backend/v1/admin/fm", headers=ADMIN,
                              json={"name": "Night FM", "source": "song", "item_id": "one"})
        assert station.status_code == 201, station.text
        with client.websocket_connect(f"{SOCKET}?ApiKey=admin-token",
                                      headers=ADMIN) as ws:
            ws.send_json({"type": "subscribe", "activity_days": 1,
                          "topics": ["devices", "status", "failures", "stations", "nonsense"]})
            first = until(ws, "devices", "status", "failures", "stations")
            assert first["devices"]["devices"] == []
            get = client.get("/backend/v1/admin/status", headers=ADMIN).json()
            assert first["status"]["catalogue"] == get["catalogue"]
            assert first["status"]["audiomuse"]["task"] == get["audiomuse"]["task"]
            assert first["status"]["jellyfin_ready"] is True
            assert first["failures"] == {"failures": []}
            stations = first["stations"]
            assert [s["name"] for s in stations["settings"]["stations"]] == ["Night FM"]
            assert stations["live"]["stations"][0]["now"]["item"]["Id"] == "one"
            # Nothing changes: nothing is sent again, only pings.
            for _ in range(3):
                assert ws.receive_json() == {"type": "ping"}
            # A file fails: the failures, and only they, come again.
            with app.state.catalogue.db() as db:
                db.execute("INSERT INTO acoustic_failures (item_id, name, path, reason, "
                           "first_failed, last_failed) VALUES ('x', 'Song', '/m/a/Song.mp3', "
                           "'unreadable', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')")
            message = ws.receive_json()
            while message["type"] == "ping":
                message = ws.receive_json()
            assert message["type"] == "failures"
            assert [f["item_id"] for f in message["data"]["failures"]] == ["x"]
            # Another view: the activity chart comes; leaving status and coming back sends
            # it again (the page may have dropped it).
            ws.send_json({"type": "subscribe", "topics": ["devices", "activity"],
                          "activity_days": 3})
            assert len(until(ws, "activity")["activity"]["points"]) >= 3 * 96
            ws.send_json({"type": "subscribe", "topics": ["devices", "status"]})
            assert "catalogue" in until(ws, "status")["status"]
            assert ws.receive_json() == {"type": "ping"}


def test_listeners_get_their_devices_but_not_the_admin_topics(tmp_path):
    with dashboard_world(tmp_path) as (world, app, client):
        with client.websocket_connect(SOCKET, headers={"X-Emby-Token": "bob-token"}) as ws:
            ws.send_json({"type": "subscribe", "topics": ["devices", "status", "stations"]})
            refused = ws.receive_json()
            assert refused["type"] == "error"
            assert refused["topics"] == ["stations", "status"]
            assert until(ws, "devices")["devices"]["devices"] == []
            assert ws.receive_json() == {"type": "ping"}
        assert not app.state.devices.hub.listening
