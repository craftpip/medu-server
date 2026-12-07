import asyncio
import hashlib
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask, BackgroundTasks
from starlette.middleware.base import BaseHTTPMiddleware

from . import activity, libraries
from .acoustic import Acoustic
from .api import router
from .audiomuse import AudioMuse, ProviderUnavailable
from .beds import Beds
from .breaks import Breaks
from .catalogue import Catalogue
from .config import Settings
from .dashboard import Dashboard
from .devices import Devices, client_info
from .echo import Echo
from .echo import router as echo_router
from .experience import Experience
from .fm import FM
from .jellyfin import Jellyfin, key, valid_id
from .proxy import proxy_http, proxy_websocket
from .recommendations import Recommendations
from .rj import AI
from .taste import Taste

VERSION = "0.2.0"
logger = logging.getLogger(__name__)
MIX_ROUTE = re.compile(r"^/(?:Items|Songs|Albums|Artists)/([A-Za-z0-9_-]+)/InstantMix$", re.I)
# Jellyfin routes are case-insensitive; match lower-cased paths.
PLAYBACK = {"/sessions/playing": "start", "/sessions/playing/progress": "progress",
            "/sessions/playing/stopped": "stop"}
CAPABILITIES = {"/sessions/capabilities", "/sessions/capabilities/full"}
# Favouriting an item, by any client (old and new Jellyfin routes).
# A MĒDU FM break's audio and pictures, which the gateway answers for itself.
BREAK_AUDIO = re.compile(r"^/audio/([0-9a-f]{32})/(?:universal|stream|stream\.mp3|stream\.\w+)$")
BREAK_IMAGE = re.compile(r"^/items/([0-9a-f]{32})/images/")
FAVORITE = re.compile(r"^/(?:users/[^/]+/favoriteitems|userfavoriteitems)/([A-Za-z0-9_-]{1,64})$")


class BackendOnly:
    """Apply the backend middleware to /backend only.

    BaseHTTPMiddleware re-pipes every response body through a memory stream; media
    streams and other Jellyfin traffic must pass straight through.
    """

    def __init__(self, app, dispatch):
        self.app = app
        self.backend = BaseHTTPMiddleware(app, dispatch=dispatch)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (
            scope["path"] == "/backend" or scope["path"].startswith("/backend/")
        ):
            await self.backend(scope, receive, send)
        else:
            await self.app(scope, receive, send)


class NoCookies(DefaultCookiePolicy):
    """The shared gateway client must never carry one user's cookies to another."""

    def set_ok(self, cookie, request):
        return False


async def playback_hooks(request, payload, kind):
    """After Jellyfin accepted a playback report: listening history and MĒDU Party."""
    try:
        identity = await request.app.state.jellyfin.identity(request)
    except Exception:
        logger.warning("Playback report could not be attributed to a user")
        return
    await capture_playback(request, identity, payload, kind)
    try:
        await request.app.state.devices.observe(identity, client_info(request.headers),
                                                payload, kind)
    except Exception:
        logger.warning("Device state could not be recorded")


async def capabilities_hook(request):
    """A device announced itself: tell that user's device listeners."""
    try:
        identity = await request.app.state.jellyfin.identity(request)
    except Exception:
        return
    request.app.state.devices.hub.changed(identity.user_id)


async def favorite_hook(request, item_id, liked):
    """A track was favourited (or not) through the gateway, from any app: that is a like for
    MĒDU's recommendations. Un-favouriting clears a like, but never a dislike."""
    try:
        identity = await request.app.state.jellyfin.identity(request)
        item = await request.app.state.jellyfin.item(identity, item_id)
    except Exception:
        return
    if item.get("Type") != "Audio":
        return
    experience = request.app.state.experience
    if liked:
        experience.feedback(identity.user_id, item["Id"], "like")
    else:
        feedback, _, _ = experience.signals(identity.user_id)
        if feedback.get(item["Id"]) == "like":
            experience.feedback(identity.user_id, item["Id"], "neutral")


async def capture_playback(request, identity, payload, kind):
    try:
        jf = request.app.state.jellyfin
        item_id = payload.get("ItemId", "")
        if not isinstance(item_id, str) or not item_id:
            return
        credential = json.dumps(identity.headers, sort_keys=True)
        session = str(payload.get("PlaySessionId") or item_id)[:256]
        session = hashlib.sha256((credential + session).encode()).hexdigest()
        # At least one report per session, and the terminal report, validate visibility.
        # Do not perform two Jellyfin calls every time a progress event is reported.
        if kind == "progress":
            with request.app.state.catalogue.db() as db:
                existing = db.execute(
                    "SELECT item_id FROM listening WHERE user_id=? AND session_id=?",
                    (identity.user_id, session),
                ).fetchone()
            if not existing or key(existing["item_id"]) != key(item_id):
                return
            item = {"Id": existing["item_id"]}
        else:
            try:
                item = await jf.item(identity, item_id)
            except HTTPException:
                request.app.state.experience.clear_recording(identity.user_id, session)
                return
        # Clients commonly send "PositionTicks": null on the start report.
        position = max(0, min(86400, float(payload.get("PositionTicks") or 0) / 10_000_000))
        request.app.state.experience.capture(
            identity.user_id, session, item["Id"], kind, position, bool(payload.get("IsPaused"))
        )
    except Exception:
        # Telemetry must never turn successful Jellyfin playback into an error.
        logger.warning("Playback telemetry could not be recorded")
        return


# How often to ask Jellyfin whether songs were added or removed (one tiny request).
CHANGE_CHECK_SECONDS = 5 * 60


def create_app(settings: Settings | None = None, *, transport=None):
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        # Streams have no read timeout, but a saturated pool must fail rather than hang.
        timeout = httpx.Timeout(None, connect=settings.upstream_connect_timeout, pool=30)
        limits = httpx.Limits(max_connections=1000, max_keepalive_connections=50)
        async with (
            httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False,
                              transport=transport, limits=limits,
                              cookies=CookieJar(policy=NoCookies())) as gateway,
            httpx.AsyncClient(trust_env=False, transport=transport) as indexer,
            httpx.AsyncClient(trust_env=False, transport=transport,
                              cookies=CookieJar(policy=NoCookies())) as provider_client,
        ):
            app.state.settings = settings
            app.state.gateway = gateway
            app.state.catalogue = Catalogue(settings, indexer)
            app.state.jellyfin = Jellyfin(
                settings, gateway, lambda library, ids: libraries.members(
                    app.state.catalogue, library, ids))
            app.state.experience = Experience(app.state.catalogue)
            app.state.devices = Devices(settings, app.state.jellyfin, app.state.catalogue)
            app.state.acoustic = Acoustic(app.state.catalogue)
            if settings.acoustic_auto_analysis:
                # Checked after each sync: a sync can discover music folders to analyse.
                app.state.catalogue.on_complete = (
                    lambda: app.state.acoustic.available and app.state.acoustic.start())
                if app.state.acoustic.available and app.state.acoustic.resume:
                    app.state.acoustic.start()
            app.state.audiomuse = AudioMuse(settings, provider_client)

            async def audiomuse_after_sync(run):
                """Analyse new songs with AudioMuse when a sync finds the library changed
                (an admin turns this on from the dashboard)."""
                catalogue = app.state.catalogue
                if not run.get("added") or catalogue.meta("audiomuse_after_sync") != "1":
                    return
                if not app.state.audiomuse.configured:
                    return
                try:
                    task = await app.state.audiomuse.task(0)
                    if task and str(task.get("status") or "").upper() in catalogue.ACTIVE:
                        return  # already analysing; it will pick the new songs up next time
                    started = await app.state.audiomuse.start(0)
                except ProviderUnavailable:
                    logger.warning("New songs found, but AudioMuse could not be reached")
                    return
                catalogue.set_meta("audiomuse_auto_last", json.dumps({
                    "at": datetime.now(timezone.utc).isoformat(), "added": run["added"],
                    "task_id": started.get("task_id"), "sync_run": run["id"]}))
                logger.info("Library changed (%s new songs): started AudioMuse analysis",
                            run["added"])

            app.state.catalogue.after_sync.append(audiomuse_after_sync)
            app.state.ai = AI(app.state.catalogue, settings.ffmpeg_path, transport=transport,
                              audio_dir=settings.database_path.parent / "fm_audio")
            app.state.breaks = Breaks(app.state.catalogue, app.state.jellyfin, app.state.ai)
            app.state.fm = FM(app.state.catalogue, app.state.jellyfin, app.state.audiomuse,
                              app.state.breaks)
            app.state.breaks.clock = lambda: app.state.fm.clock()
            app.state.fm.devices = app.state.devices
            app.state.beds = Beds(app.state.breaks, app.state.jellyfin, app.state.fm)
            app.state.dashboard = Dashboard(app.state, VERSION)
            app.state.taste = Taste(app.state.jellyfin, app.state.audiomuse,
                                    app.state.experience)
            app.state.recommendations = Recommendations(
                app.state.jellyfin, app.state.audiomuse, app.state.acoustic,
                app.state.experience, app.state.taste,
            )
            app.state.fm.recommendations = app.state.recommendations

            async def scheduled_sync():
                # Full sync every SYNC_INTERVAL_HOURS, counted from the last sync (not from
                # process start: a restart must not postpone it). In between, ask Jellyfin how
                # many songs it has every few minutes and sync at once when that changes, so
                # new downloads show up in minutes instead of hours.
                interval = (settings.sync_interval_hours or 0) * 3600
                while True:
                    catalogue = app.state.catalogue
                    due = catalogue.seconds_until_due(interval) if interval else CHANGE_CHECK_SECONDS
                    await asyncio.sleep(max(60, min(due, CHANGE_CHECK_SECONDS)))
                    if catalogue.task and not catalogue.task.done():
                        continue  # a sync is already running
                    try:
                        if interval and catalogue.seconds_until_due(interval) <= 1:
                            app.state.experience.prune()
                            app.state.devices.prune()
                            catalogue.start()
                            continue
                        upstream = await catalogue.upstream_count()
                        known = catalogue.status()["tracks"]
                        if upstream is not None and upstream != known:
                            logger.info("Jellyfin has %s songs, the catalogue %s: syncing now",
                                        upstream, known)
                            catalogue.start()
                    except Exception:  # never let the scheduler die
                        logger.exception("Scheduled catalogue check failed")

            async def retry_skipped_songs(catalogue, task):
                """AudioMuse sometimes finishes a run without analysing songs it was meant to
                (it works folder by folder). When the per-song check finds songs it still
                doesn't have, start one more run, once for each new set of missing songs."""
                if catalogue.meta("audiomuse_after_sync") != "1":
                    return
                if task and str(task.get("status") or "").upper() in catalogue.ACTIVE:
                    return
                missing = activity.missing_ids(catalogue)
                if not missing:
                    return
                mark = hashlib.sha256(",".join(missing).encode()).hexdigest()
                if catalogue.meta("audiomuse_retry_for") == mark:
                    return  # already retried for exactly these songs
                started = await app.state.audiomuse.start(0)
                catalogue.set_meta("audiomuse_retry_for", mark)
                catalogue.set_meta("audiomuse_auto_last", json.dumps({
                    "at": datetime.now(timezone.utc).isoformat(), "added": len(missing),
                    "task_id": started.get("task_id"), "reason": "retry"}))
                logger.info("AudioMuse still misses %s songs: started another run", len(missing))

            async def sample_progress():
                # AudioMuse doesn't date its analyses, and nothing records how many songs are
                # still waiting, so sample both every few minutes for the status page chart.
                await asyncio.sleep(60)  # let startup settle; the status page samples too
                while True:
                    catalogue = app.state.catalogue
                    tracks = catalogue.status()["tracks"]
                    songs = covered = None
                    catching_up = False
                    if app.state.audiomuse.configured:
                        try:
                            task = await app.state.audiomuse.task(tracks)
                            catalogue.record_audiomuse(task)  # running/finished, before/after
                            songs = (task.get("songs_analyzed") if task else
                                     await app.state.audiomuse.songs_analyzed())
                            activity.record_audiomuse_count(catalogue, songs)
                            await activity.check_audiomuse(catalogue, app.state.audiomuse)
                            coverage = activity.audiomuse_coverage(catalogue, 0)
                            covered = coverage["known"] if coverage["complete"] else None
                            catching_up = not coverage["complete"]
                            if coverage["complete"] and coverage["missing_count"]:
                                await retry_skipped_songs(catalogue, task)
                        except Exception:  # never let the sampler die
                            logger.exception("Could not sample AudioMuse's song count")
                    try:
                        # Held failures aren't waiting: they need a Retry, not analysis time.
                        local = (app.state.acoustic.status()["analyzed"]
                                 + app.state.acoustic.held_count()
                                 if app.state.acoustic.available else None)
                        # Pending uses the exact per-track check (None until it covers all).
                        activity.record_pending(catalogue, tracks, local, covered)
                    except Exception:
                        logger.exception("Could not sample pending songs")
                    # Until every track has been checked once, keep going (a minute apart).
                    await asyncio.sleep(60 if catching_up else activity.SAMPLE_SECONDS)

            background = []
            if settings.indexing_configured:
                background.append(asyncio.create_task(scheduled_sync()))
            background.append(asyncio.create_task(sample_progress()))
            try:
                yield
            finally:
                # Cancel without awaiting first: awaiting here would let a running local
                # analysis finish as "completed" instead of being marked resumable.
                for task in background:
                    task.cancel()
                await app.state.beds.close()
                await app.state.fm.close()
                await app.state.ai.close()
                await app.state.catalogue.close()
                await app.state.acoustic.close()
                await app.state.devices.hub.close()
                await asyncio.gather(*background, return_exceptions=True)

    app = FastAPI(
        title="MEDU Server", version=VERSION, lifespan=lifespan,
        docs_url="/backend/docs", redoc_url=None, openapi_url="/backend/openapi.json",
    )
    app.state.echo = Echo()  # MĒDU Echo: in memory only, for this process's lifetime

    async def backend_headers(request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            # Compare host only: behind a TLS-terminating proxy the browser origin is
            # https while this process sees http. Auth is header-based (no cookies), so
            # this is defence in depth against cross-site form posts.
            if origin and urlsplit(origin).netloc.lower() != (
                request.headers.get("host", "").lower()
            ):
                return JSONResponse({"detail": "Cross-origin requests are not allowed"},
                                    status_code=403)
        if request.method in {"POST", "PUT", "PATCH"}:
            chunks, size = [], 0
            # Audio sent to MĒDU FM (an ad, a voice's clip, a bed track) is a whole file.
            path = request.url.path
            most = 100 * 1024 * 1024 if path.startswith("/backend/v1/admin/fm/") and (
                path.endswith(("/audio", "/voices/clone", "/jingle/upload")) or "/fm/beds/" in path) else 65536
            async for chunk in request.stream():
                size += len(chunk)
                if size > most:
                    return JSONResponse({"detail": "Request body is too large"}, status_code=413)
                chunks.append(chunk)
            request._body = b"".join(chunks)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if not request.url.path.startswith("/backend/docs"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                # blob: for media: the dashboard plays FM voices, links and ads it fetched
                # with the sign-in header.
                "img-src 'self' data:; media-src 'self' blob:; frame-ancestors 'none'; "
                "base-uri 'none'"
            )
        return response

    app.add_middleware(BackendOnly, dispatch=backend_headers)

    @app.get("/backend/v1/health")
    async def health():
        return {"status": "ok", "version": VERSION}

    @app.get("/backend/v1/capabilities")
    async def capabilities():
        return {"jellyfin_gateway": True, "per_user_login": True,
                "catalogue_sync": settings.indexing_configured,
                "audio_analysis": bool(settings.audiomuse_url),
                "vibe_search": bool(settings.audiomuse_url),
                "vibe_steering": bool(settings.audiomuse_url), "taste_profile": True,
                "local_acoustic": app.state.acoustic.available,
                "personal_recommendations": True, "radio": True, "radio_sync": True,
                "smart_mix": settings.enable_smart_mix,
                "devices": True, "fm": True, "exclusive_playback": settings.exclusive_playback,
                "live_audio": {"udp": True, "relay": True, "codecs": ["pcm_s16le"]},
                "availability_note": "Configured capabilities; check provider index readiness"}

    @app.get("/backend/v1/admin/catalogue")
    async def catalogue_status(request: Request):
        await app.state.jellyfin.identity(request, admin=True)
        return app.state.catalogue.status()

    @app.post("/backend/v1/admin/catalogue/sync", status_code=202)
    async def catalogue_sync(request: Request):
        await app.state.jellyfin.identity(request, admin=True)
        if not settings.indexing_configured:
            raise HTTPException(503, "Indexing account is not configured")
        run_id = app.state.catalogue.start()
        if run_id is None:
            raise HTTPException(409, "Catalogue synchronization is already running")
        return {"run_id": run_id, "state": "running"}

    app.include_router(router)
    app.include_router(echo_router)  # Before the catch-all Jellyfin WebSocket proxy.
    app.mount("/backend/assets", StaticFiles(directory=Path(__file__).parent / "static"),
              name="backend-assets")

    @app.api_route(
        "/backend/{path:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def unknown_backend(path: str):
        raise HTTPException(404, "Unknown backend endpoint")

    @app.api_route(
        "/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )
    async def jellyfin(request: Request, path: str):
        def active():
            # Evaluated only for intercepted routes: never query SQLite per media request.
            return settings.enable_smart_mix and (
                app.state.audiomuse.configured or app.state.acoustic.has_features()
            )

        lower_path = request.url.path.lower()
        query = {k.lower(): v for k, v in request.query_params.items()}
        breaks = app.state.breaks
        if request.method in ("GET", "HEAD") and breaks.known:
            found = BREAK_AUDIO.match(lower_path)
            if found and breaks.is_break(found[1]):
                await app.state.jellyfin.identity(request)
                path = await breaks.audio(found[1])
                if path:
                    return FileResponse(path, media_type="audio/mpeg",
                                        headers={"Cache-Control": "private, max-age=86400"})
            found = BREAK_IMAGE.match(lower_path)
            if found and breaks.is_break(found[1]):
                raise HTTPException(404, "A break has no picture")
        match = MIX_ROUTE.fullmatch(request.url.path) if request.method == "GET" else None
        if match and active():
            identity = await app.state.jellyfin.identity(request)
            if query.get("userid") and key(query["userid"]) != key(identity.user_id):
                raise HTTPException(403, "UserId does not match the authenticated user")
            # Permission probe: if Jellyfin itself refuses this user an Instant Mix,
            # the smart mix must not bypass that decision.
            native = await app.state.jellyfin.native_mix(identity, match[1], 1)
            if not isinstance(native, list):
                raise HTTPException(502, "Jellyfin did not return an Instant Mix")
            if query.get("parentid"):
                valid_id(query["parentid"])
            try:
                limit = max(1, min(100, int(query.get("limit", "50"))))
            except ValueError:
                raise HTTPException(422, "Invalid limit") from None
            result = await app.state.recommendations.similar(
                identity, match[1], limit, query.get("parentid")
            )
            seed = await app.state.jellyfin.item(identity, match[1])
            if seed.get("Type") == "Audio":
                seed_items = await app.state.jellyfin.hydrate(identity, [seed["Id"]],
                                                             query.get("parentid"))
                if seed_items:
                    result["items"] = (seed_items + result["items"])[:limit]
            items = result["items"]
            return JSONResponse({"Items": items, "TotalRecordCount": len(items), "StartIndex": 0},
                                headers={"X-Medu-Source": result["source"],
                                         "Cache-Control": "no-store"})
        if (settings.replace_audio_suggestions and request.method == "GET"
                and lower_path == "/items/suggestions"
                and query.get("mediatype", query.get("type", "")).lower() == "audio"
                and active()):
            identity = await app.state.jellyfin.identity(request)
            if query.get("userid") and key(query["userid"]) != key(identity.user_id):
                raise HTTPException(403, "UserId does not match the authenticated user")
            try:
                limit = max(1, min(100, int(query.get("limit", "30"))))
            except ValueError:
                raise HTTPException(422, "Invalid limit") from None
            result = await app.state.recommendations.home(identity, limit, query.get("parentid"))
            return JSONResponse({"Items": result["items"], "TotalRecordCount": result["count"],
                                 "StartIndex": 0}, headers={"X-Medu-Source": result["source"],
                                                           "Cache-Control": "no-store"})
        payload = None
        if (request.method == "POST" and lower_path in PLAYBACK and breaks.known
                and request.headers.get("content-length", "").isdigit()
                and 0 < int(request.headers["content-length"]) <= 65536):
            # A break isn't a Jellyfin item: its playback reports stop here, and aren't
            # listening history. Peek without consuming what goes on to Jellyfin.
            body = await request.body()
            try:
                report = json.loads(body) if body else {}
            except ValueError:
                report = {}
            if isinstance(report, dict) and breaks.is_break(str(report.get("ItemId") or "")):
                return Response(status_code=204)
        if request.method == "POST" and lower_path in PLAYBACK:
            # Playback reports are small; all other bodies remain fully streaming.
            try:
                length = int(request.headers.get("content-length", "0"))
            except ValueError:
                length = 0
            if 0 < length <= 65536:
                try:
                    data = await request.json()
                    if isinstance(data, dict):
                        payload = data
                except (ValueError, UnicodeDecodeError):
                    pass
        response = await proxy_http(request, app.state.gateway, settings.jellyfin_url)
        if payload is not None and 200 <= response.status_code < 300:
            tasks = BackgroundTasks()
            if response.background:
                tasks.tasks.append(response.background)
            tasks.tasks.append(BackgroundTask(playback_hooks, request, payload,
                                              PLAYBACK[lower_path]))
            response.background = tasks
        elif (request.method in ("POST", "DELETE") and 200 <= response.status_code < 300
              and (favorite := FAVORITE.match(lower_path))):
            tasks = BackgroundTasks()
            if response.background:
                tasks.tasks.append(response.background)
            # The id from the original path (the match is on the lower-cased one).
            item_id = request.url.path.rsplit("/", 1)[1]
            tasks.tasks.append(BackgroundTask(favorite_hook, request, item_id,
                                              request.method == "POST"))
            response.background = tasks
        elif (request.method == "POST" and lower_path in CAPABILITIES
              and 200 <= response.status_code < 300 and app.state.devices.hub.listening):
            tasks = BackgroundTasks()
            if response.background:
                tasks.tasks.append(response.background)
            tasks.tasks.append(BackgroundTask(capabilities_hook, request))
            response.background = tasks
        return response

    @app.websocket("/{path:path}")
    async def jellyfin_websocket(websocket: WebSocket, path: str):
        await proxy_websocket(websocket, settings.jellyfin_url, settings.upstream_connect_timeout)

    return app
