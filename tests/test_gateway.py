import asyncio
import json
import socket
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
from starlette.requests import Request
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from medu_server import libraries
from medu_server.app import create_app
from medu_server.config import Settings
from medu_server.proxy import filtered_headers, proxy_http, upstream_url


def settings(tmp_path, **overrides):
    return Settings(
        jellyfin_url=overrides.pop("jellyfin_url", "http://jellyfin.test/jellyfin"),
        database_path=tmp_path / "catalogue.sqlite3", **overrides,
    )


@asynccontextmanager
async def client_for(config, handler):
    app = create_app(config, transport=httpx.MockTransport(handler))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
        ) as client:
            yield app, client


def streamed(status=200, body=b"", headers=None):
    return httpx.Response(status, stream=httpx.ByteStream(body), headers=headers)


async def test_login_is_passed_through_and_cookies_never_cross_users(tmp_path):
    seen = []

    async def upstream(request):
        seen.append((request.headers, await request.aread()))
        return streamed(body=b'{"AccessToken":"player-token"}', headers={
            "content-type": "application/json", "set-cookie": "session=alice; Path=/",
        })

    config = settings(tmp_path, jellyfin_username="indexer", jellyfin_password="private")
    async with client_for(config, upstream) as (_, client):
        response = await client.post("/Users/AuthenticateByName", json={"Username": "alice"})
        assert response.json()["AccessToken"] == "player-token"
        assert response.headers["set-cookie"] == "session=alice; Path=/"
        client.cookies.clear()  # A different player, not the browser's own cookie jar.
        await client.get("/Items", headers={"X-Emby-Token": "bob-token"})
    assert json.loads(seen[0][1]) == {"Username": "alice"}
    assert seen[1][0]["x-emby-token"] == "bob-token"
    assert "cookie" not in seen[1][0]
    assert all("private" not in str(headers) for headers, _ in seen)


async def test_audio_range_head_and_duplicate_query_passthrough(tmp_path):
    async def upstream(request):
        assert request.url.path == "/jellyfin/Audio/abc/stream"
        assert request.url.query == b"api_key=user-token&tag=a&tag=b"
        assert request.headers["range"] == "bytes=4-7"
        assert request.headers["host"] == "jellyfin.test"
        return streamed(206, b"" if request.method == "HEAD" else b"data", headers={
            "content-range": "bytes 4-7/100", "content-length": "4",
            "accept-ranges": "bytes", "content-type": "audio/flac",
        })

    async with client_for(settings(tmp_path), upstream) as (_, client):
        for method in ("GET", "HEAD"):
            response = await client.request(
                method, "/Audio/abc/stream?api_key=user-token&tag=a&tag=b",
                headers={"Range": "bytes=4-7"},
            )
            assert response.status_code == 206
            assert response.headers["content-range"] == "bytes 4-7/100"
            assert response.content == (b"data" if method == "GET" else b"")


async def test_upstream_error_and_redirect_not_followed(tmp_path):
    async def upstream(request):
        if request.url.path.endswith("/bad"):
            raise httpx.ConnectError("internal diagnostic", request=request)
        return streamed(302, headers={"location": "http://jellyfin.test/jellyfin/web/index.html"})

    async with client_for(settings(tmp_path), upstream) as (_, client):
        assert (await client.get("/bad")).status_code == 502
        response = await client.get("/redirect")
        assert response.status_code == 302
        assert response.headers["location"] == "/web/index.html"


@pytest.mark.parametrize("token,status", [(None, 401), ("invalid", 401), ("regular", 403)])
async def test_admin_routes_reject_non_admins(tmp_path, token, status):
    async def upstream(request):
        assert request.url.path == "/jellyfin/Users/Me"
        if request.headers["x-emby-token"] == "invalid":
            return httpx.Response(401)
        return httpx.Response(200, json={"Id": "regular", "Policy": {"IsAdministrator": False}})

    async with client_for(settings(tmp_path), upstream) as (_, client):
        headers = {"X-Emby-Token": token} if token else {}
        response = await client.get("/backend/v1/admin/catalogue", headers=headers)
        assert response.status_code == status


async def test_catalogue_pages_service_account_and_no_user_data(tmp_path):
    seen = []

    async def upstream(request):
        seen.append(request)
        if request.url.path.endswith("/Users/Me"):
            assert request.headers["x-emby-token"] == "admin-token"
            return httpx.Response(200, json={"Policy": {"IsAdministrator": True}})
        if request.url.path.endswith("/AuthenticateByName"):
            assert json.loads(await request.aread()) == {"Username": "indexer", "Pw": "secret"}
            return httpx.Response(200, json={"AccessToken": "index-token", "User": {"Id": "svc"}})
        assert request.headers["authorization"].endswith('Token="index-token"')
        if request.url.path.endswith("/Logout"):
            return httpx.Response(204)
        if request.url.path.endswith("/Library/VirtualFolders"):
            return httpx.Response(200, json=[
                {"Name": "Music", "CollectionType": "music", "Locations": ["/music", "/more"]},
                {"Name": "Films", "CollectionType": "movies", "Locations": ["/films"]}])
        if request.url.path.endswith("/Views"):
            return httpx.Response(200, json={"Items": [
                {"Id": "Lib-1", "Name": "Music", "CollectionType": "music"},
                {"Id": "films", "CollectionType": "movies"}]})
        if request.url.params.get("ParentId") == "lib1":
            return httpx.Response(200, json={"Items": [{"Id": "0"}, {"Id": "1"}]})
        offset = int(request.url.params["StartIndex"])
        return httpx.Response(200, json={"Items": [{"Id": str(offset), "Name": "Music",
            "Path": "/music/song.flac", "UserData": {"secret": True}}], "TotalRecordCount": 2})

    config = settings(tmp_path, jellyfin_username="indexer", jellyfin_password="secret",
                      catalogue_page_size=1)
    async with client_for(config, upstream) as (app, client):
        response = await client.post("/backend/v1/admin/catalogue/sync",
                                     headers={"X-Emby-Token": "admin-token"})
        assert response.status_code == 202
        await app.state.catalogue.task
        state = app.state.catalogue.status()
        assert state["tracks"] == 2
        assert state["last_run"]["state"] == "completed"
        assert app.state.catalogue.library_roots() == ["/more", "/music"]
        assert libraries.known(app.state.catalogue) == [
            {"id": "lib1", "name": "Music", "tracks": 2}]
        with app.state.catalogue.db() as db:
            assert db.execute("SELECT COUNT(*) FROM track_library WHERE library_id='lib1'"
                              ).fetchone()[0] == 2
        with app.state.catalogue.db() as db:
            assert "UserData" not in db.execute("SELECT metadata FROM tracks").fetchone()[0]
    assert len([r for r in seen if r.url.path.endswith("/Items")
                and "ParentId" not in r.url.params]) == 2
    assert seen[-1].url.path.endswith("/Logout")


async def test_failed_sync_retains_previous_tracks_and_sanitizes_error(tmp_path):
    async def upstream(request):
        raise httpx.ConnectError("password=do-not-persist", request=request)

    config = settings(tmp_path, jellyfin_username="indexer", jellyfin_password="secret")
    async with client_for(config, upstream) as (app, _):
        catalogue = app.state.catalogue
        with catalogue.db() as db:
            db.execute("INSERT INTO tracks VALUES ('old', '{}', 0)")
        catalogue.start()
        await catalogue.task
        state = catalogue.status()
        assert state["tracks"] == 1
        assert state["last_run"]["state"] == "failed"
        assert "do-not-persist" not in str(state)


def test_hop_headers_and_fixed_origin():
    headers = filtered_headers([
        (b"Connection", b"secret-header, keep-alive"), (b"secret-header", b"value"),
        (b"X-Emby-Token", b"user"), (b"X-Forwarded-For", b"spoofed"),
    ], request=True)
    assert headers == [(b"X-Emby-Token", b"user")]
    url = upstream_url("http://jellyfin.test/base", b"//evil.test/a%2Fb", b"x=1&x=2")
    assert url.host == "jellyfin.test"
    assert url.raw_path == b"/base/evil.test/a%2Fb?x=1&x=2"


@pytest.mark.parametrize("url", ["ftp://server", "http://user:pass@server", "http://server?key=x"])
def test_reject_unsafe_upstream_configuration(tmp_path, url):
    with pytest.raises(ValueError):
        settings(tmp_path, jellyfin_url=url)


async def test_websocket_text_binary_and_query_credentials(tmp_path):
    async def echo(connection):
        assert connection.request.path == "/socket?api_key=player-token"
        async for message in connection:
            await connection.send(message)

    async with serve(echo, "127.0.0.1", 0) as upstream:
        upstream_port = upstream.sockets[0].getsockname()[1]
        app = create_app(settings(tmp_path, jellyfin_url=f"http://127.0.0.1:{upstream_port}"))
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        task.result()
                    await asyncio.sleep(0.01)
            uri = f"ws://127.0.0.1:{port}/socket?api_key=player-token"
            async with connect(uri, proxy=None) as ws:
                for message in ("hello", b"binary"):
                    await ws.send(message)
                    assert await asyncio.wait_for(ws.recv(), timeout=5) == message
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=10)
            sock.close()


async def test_stream_is_incremental_and_closes_on_client_stop():
    released = asyncio.Event()

    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"first chunk"
            await asyncio.Event().wait()  # Must not be buffered before returning the first chunk.

        async def aclose(self):
            released.set()

    async def upstream(request):
        return httpx.Response(200, stream=SlowStream())

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    request = Request({
        "type": "http", "method": "GET", "path": "/Audio/1/stream",
        "raw_path": b"/Audio/1/stream", "query_string": b"", "headers": [],
    }, receive)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        response = await proxy_http(request, client, "http://upstream.test")
        async with asyncio.timeout(2):
            assert await anext(response.body_iterator) == b"first chunk"
        await response.body_iterator.aclose()
        assert released.is_set()


async def test_timeout_returns_sanitized_gateway_response(tmp_path):
    async def upstream(request):
        raise httpx.ConnectTimeout("token=never-expose", request=request)

    async with client_for(settings(tmp_path), upstream) as (_, client):
        response = await client.get("/System/Info")
        assert response.status_code == 504
        assert "never-expose" not in response.text


async def test_query_tokens_keep_their_authorization_style(tmp_path):
    seen = []

    async def upstream(request):
        seen.append(request.headers)
        return httpx.Response(200, json={"Id": "user", "Policy": {"IsAdministrator": False}})

    async with client_for(settings(tmp_path), upstream) as (_, client):
        assert (await client.get("/backend/v1/me?ApiKey=abc123")).status_code == 200
        assert (await client.get("/backend/v1/me?api_key=old456")).status_code == 200
    assert seen[0]["authorization"] == 'MediaBrowser Token="abc123"'
    assert "x-emby-token" not in seen[0]
    assert seen[1]["x-emby-token"] == "old456"
    assert "authorization" not in seen[1]


def test_sync_schedule_counts_from_last_run_not_process_start(tmp_path):
    from datetime import datetime, timedelta, timezone

    from medu_server.catalogue import Catalogue

    catalogue = Catalogue(settings(tmp_path), None)
    assert catalogue.seconds_until_due(3600) == 3600
    started = (datetime.now(timezone.utc) - timedelta(minutes=50)).isoformat()
    with catalogue.db() as db:
        db.execute("INSERT INTO runs(state, started) VALUES ('completed', ?)", (started,))
    assert 500 < catalogue.seconds_until_due(3600) < 700
    assert catalogue.seconds_until_due(1800) < 0


def test_progress_eta_uses_recent_rate(monkeypatch):
    from medu_server import catalogue as catalogue_module

    clock = [0.0]
    monkeypatch.setattr(catalogue_module.time, "monotonic", lambda: clock[0])
    progress = catalogue_module.Progress(window=300)
    progress.record(0)
    assert progress.eta(100) is None  # one sample: still estimating
    clock[0] = 10
    progress.record(500)  # a burst of fast skips
    for _ in range(40):
        clock[0] += 10
        progress.record(progress.samples[-1][1] + 1)  # then 1 item per 10 s
    # Window has dropped the burst: 460 left at 0.1/s, not the whole-run average.
    assert abs(progress.eta(1000) - 4600) < 1


def test_progress_eta_with_explicit_remaining(monkeypatch):
    from medu_server import catalogue as catalogue_module

    clock = [0.0]
    monkeypatch.setattr(catalogue_module.time, "monotonic", lambda: clock[0])
    progress = catalogue_module.Progress()
    for work in range(4):  # 1 real analysis every 10 s; skips are never recorded
        progress.record(work)
        clock[0] += 10
    assert progress.eta(10_000, remaining=60) == 600
