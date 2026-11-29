import asyncio
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import Request, WebSocket, WebSocketDisconnect
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, StreamingResponse
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

HOP_HEADERS = {
    b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization",
    b"te", b"trailer", b"transfer-encoding", b"upgrade",
}


def filtered_headers(headers, *, request=False):
    """Strip hop-by-hop headers including names nominated by Connection."""
    blocked = set(HOP_HEADERS)
    for name, value in headers:
        if name.lower() == b"connection":
            blocked.update(part.strip().lower() for part in value.split(b","))
    if request:
        blocked.update({b"host", b"forwarded", b"x-forwarded-for", b"x-forwarded-host",
                        b"x-forwarded-proto"})
    return [(k, v) for k, v in headers if k.lower() not in blocked]


def upstream_url(base: str, raw_path: bytes, query: bytes):
    # Build a path on a fixed origin, never resolve a user-supplied absolute URL.
    url = httpx.URL(base)
    path = url.raw_path.rstrip(b"/") + b"/" + raw_path.lstrip(b"/")
    return url.copy_with(raw_path=path + (b"?" + query if query else b""))


def rewrite_location(location: bytes, base: str):
    text = location.decode("latin-1")
    target, origin = urlsplit(text), urlsplit(base)
    prefix = origin.path.rstrip("/")
    if target.netloc and (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
        return location
    if target.path == prefix or target.path.startswith(prefix + "/"):
        path = target.path[len(prefix):] or "/"
        return urlunsplit(("", "", path, target.query, target.fragment)).encode("latin-1")
    return location


async def proxy_http(request: Request, client: httpx.AsyncClient, base: str):
    headers = filtered_headers(request.headers.raw, request=True)
    names = {name.lower() for name, _ in request.headers.raw}
    if b"accept-encoding" not in names:
        # httpx would otherwise add gzip/deflate, and raw relaying would hand
        # compressed bytes to a client that never asked for them.
        headers.append((b"accept-encoding", b"identity"))
    url = upstream_url(base, request.scope["raw_path"], request.scope["query_string"])
    # Only stream a body when the client sent one; a generator always makes httpx
    # emit "Transfer-Encoding: chunked", even for bodyless GET/HEAD requests.
    has_body = b"content-length" in names or b"transfer-encoding" in names
    outgoing = client.build_request(
        request.method, url, headers=headers, content=request.stream() if has_body else None
    )
    try:
        upstream = await client.send(outgoing, stream=True)
    except httpx.TimeoutException:
        return JSONResponse({"detail": "Jellyfin connection timed out"}, status_code=504)
    except httpx.RequestError:
        return JSONResponse({"detail": "Jellyfin is unavailable"}, status_code=502)

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    response = StreamingResponse(
        body(), status_code=upstream.status_code,
        background=BackgroundTask(upstream.aclose),
    )
    response.raw_headers = [
        (key, rewrite_location(value, base) if key.lower() == b"location" else value)
        for key, value in filtered_headers(upstream.headers.raw)
    ]
    return response


async def proxy_websocket(websocket: WebSocket, base: str, timeout: float):
    url = upstream_url(base, websocket.scope["raw_path"], websocket.scope["query_string"])
    url = str(url.copy_with(scheme="wss" if url.scheme == "https" else "ws"))
    headers = [
        (k.decode("latin-1"), v.decode("latin-1"))
        for k, v in filtered_headers(websocket.headers.raw, request=True)
        if not k.lower().startswith(b"sec-websocket-")
    ]
    protocols = websocket.scope.get("subprotocols") or None
    try:
        async with connect(
            url, additional_headers=headers, subprotocols=protocols,
            open_timeout=timeout, max_size=None, proxy=None,
        ) as upstream:
            await websocket.accept(subprotocol=upstream.subprotocol)

            async def to_server():
                while True:
                    event = await websocket.receive()
                    if event["type"] == "websocket.disconnect":
                        await upstream.close()
                        return
                    await upstream.send(
                        event["bytes"] if event.get("bytes") is not None else event["text"]
                    )

            async def to_client():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = {asyncio.create_task(to_server()), asyncio.create_task(to_client())}
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                try:
                    await websocket.close(code=1000)
                except (RuntimeError, WebSocketDisconnect):
                    pass
    except (OSError, TimeoutError, InvalidStatus, ConnectionClosed):
        try:
            await websocket.close(code=1011)
        except (RuntimeError, WebSocketDisconnect):
            pass
    except WebSocketDisconnect:
        pass
