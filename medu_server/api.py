import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, WebSocket
from fastapi import Path as PathParam
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from . import activity as activity_log
from . import libraries
from .audiomuse import ProviderUnavailable
from .devices import client_info
from .fm import DEFAULT_REFRESH_HOURS
from .jellyfin import key, valid_id

router = APIRouter(prefix="/backend")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Steer(Input):
    term: str = Field(min_length=1, max_length=64)
    direction: Literal["more", "less"] = "more"
    weight: float = Field(default=3, ge=0, le=10, allow_inf_nan=False)


class Vibe(Input):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=30, ge=1, le=100)
    library_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    # Terms from GET /v1/search/vibe/options; AudioMuse rejects unknown ones.
    steering: list[Steer] = Field(default_factory=list, max_length=10)


class Radio(Input):
    seed_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    library_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")


class Feedback(Input):
    item_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    rating: Literal["like", "dislike", "neutral"]


class Event(Input):
    event_id: str = Field(min_length=1, max_length=128)
    item_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    kind: Literal["listen", "skip", "queue_add"]
    listened_seconds: float = Field(default=0, ge=0, le=86400, allow_inf_nan=False)


class Playlist(Input):
    name: str = Field(min_length=1, max_length=120)
    item_ids: list[str] = Field(min_length=1, max_length=500)
    library_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{0,128}$")


# Milliseconds since the epoch, up to the year 2100.
EPOCH_MS = Field(default=0, ge=0, le=4_102_444_800_000)


# The library something was made in; "" = All Libraries, absent = not said (older apps).
MADE_IN = Field(default=None, pattern=r"^[A-Za-z0-9_-]{0,128}$")


class PlaylistActivityEntry(Input):
    last_played: int = EPOCH_MS
    last_updated: int = EPOCH_MS
    etag: str = Field(default="", max_length=128)
    library_id: str | None = MADE_IN


class PlaylistActivity(Input):
    activity: dict[Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")],
                   PlaylistActivityEntry] = Field(max_length=500)


class RadioStation(Input):
    # "vibe:<words>" or "artist:<id>"
    key: str = Field(pattern=r"^(vibe|artist):[^\x00-\x1f\x7f]{1,256}$")
    title: str = Field(default="", max_length=256)
    kind: Literal["vibe", "artist"] = "vibe"
    query: str = Field(default="", max_length=500)
    tags: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=10)
    steering: list[Steer] = Field(default_factory=list, max_length=10)
    mine: bool = False
    image_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,128}$")
    library_id: str | None = MADE_IN
    last_played: int = EPOCH_MS
    # When it was removed (ms); it shows while last_played is newer.
    removed: int = EPOCH_MS


class RadioStations(Input):
    radios: list[RadioStation] = Field(max_length=300)  # = RADIO_STATIONS_LIMIT


DEVICE_ID = r"^[^\x00-\x1f\x7f]{1,256}$"
ID_LIST = list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]]


class Transfer(Input):
    to: str = Field(pattern=DEVICE_ID)
    source: str | None = Field(default=None, pattern=DEVICE_ID, alias="from")


class Command(Input):
    device_id: str = Field(pattern=DEVICE_ID)
    action: Literal["play_pause", "pause", "resume", "next", "previous", "stop", "seek",
                    "volume", "mute", "unmute", "toggle_mute", "play", "play_next", "play_last",
                    "shuffle", "repeat", "queue_jump"]
    position_seconds: float | None = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    volume: int | None = Field(default=None, ge=0, le=100)
    item_ids: ID_LIST | None = Field(default=None, min_length=1, max_length=200)
    start_index: int = Field(default=0, ge=0)
    on: bool | None = None
    mode: Literal["off", "all", "one"] | None = None
    index: int | None = Field(default=None, ge=0)   # queue_jump: a queue index (see /queue)


class Analysis(Input):
    recent_albums: int = Field(default=0, ge=0, le=100000)


async def who(request, *, admin=False):
    return await request.app.state.jellyfin.identity(request, admin=admin)


# The dashboard's pages each have a real URL; they all load the same page, which shows
# the one in the address bar.
DASHBOARD_PAGES = ("status", "discover", "fm", "devices", "data")


@router.get("/", include_in_schema=False)
async def dashboard():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


for _page in DASHBOARD_PAGES:
    router.add_api_route(f"/{_page}", dashboard, methods=["GET"], include_in_schema=False)


@router.get("/v1/me")
async def me(request: Request):
    user = await who(request)
    return {"user_id": user.user_id, "administrator": user.admin}


@router.get("/v1/ready")
async def ready(request: Request):
    try:
        response = await request.app.state.gateway.get(
            request.app.state.settings.jellyfin_url + "/System/Info/Public", timeout=5
        )
        response.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(503, "Jellyfin is unavailable") from None
    return {"status": "ready"}


@router.get("/v1/tracks/{item_id}/similar")
async def similar(request: Request, item_id: str, limit: int = Query(30, ge=1, le=100),
                  library_id: str | None = None):
    user = await who(request)
    valid_id(item_id)
    if library_id:
        valid_id(library_id)
    return await request.app.state.recommendations.similar(user, item_id, limit, library_id)


@router.post("/v1/search/vibe")
async def vibe(request: Request, body: Vibe):
    return await request.app.state.recommendations.vibe(
        await who(request), body.query, body.limit, body.library_id,
        [term.model_dump() for term in body.steering],
    )


@router.get("/v1/search/vibe/options")
async def vibe_options(request: Request):
    await who(request)
    return await request.app.state.recommendations.vibe_options()


@router.get("/v1/taste")
async def taste(request: Request, library_id: str | None = None, refresh: bool = False):
    user = await who(request)
    if library_id:
        valid_id(library_id)
    return await request.app.state.recommendations.taste_pills(user, library_id, refresh)


@router.get("/v1/recommendations/home")
async def home(
    request: Request, limit: int = Query(30, ge=1, le=100), library_id: str | None = None
):
    if library_id:
        valid_id(library_id)
    return await request.app.state.recommendations.home(await who(request), limit, library_id)


@router.post("/v1/radio/sessions", status_code=201)
async def radio(request: Request, body: Radio):
    user = await who(request)
    seed = await request.app.state.jellyfin.item(user, body.seed_id)
    if body.library_id and seed.get("Type") in {None, "Audio"}:
        visible = await request.app.state.jellyfin.hydrate(user, [seed["Id"]], body.library_id)
        if not visible:
            raise HTTPException(404, "Seed track is not visible in the selected library")
    session_id = request.app.state.experience.create_radio(
        user.user_id, seed["Id"], body.library_id
    )
    return {"session_id": session_id, "seed_id": seed["Id"]}


@router.post("/v1/radio/sessions/{session_id}/next")
async def radio_next(request: Request, session_id: str, limit: int = Query(20, ge=1, le=100)):
    return await request.app.state.recommendations.next_radio(await who(request), session_id, limit)


@router.post("/v1/feedback")
async def feedback(request: Request, body: Feedback):
    user = await who(request)
    item = await request.app.state.jellyfin.item(user, body.item_id)
    request.app.state.experience.feedback(user.user_id, item["Id"], body.rating)
    request.app.state.taste.forget(user.user_id)
    return {"saved": True}


@router.post("/v1/events")
async def event(request: Request, body: Event):
    user = await who(request)
    item = await request.app.state.jellyfin.item(user, body.item_id)
    request.app.state.experience.event(user.user_id, body.event_id, item["Id"], body.kind,
                                       body.listened_seconds)
    return {"saved": True}


@router.delete("/v1/me/history", status_code=204)
async def forget(request: Request):
    user = await who(request)
    request.app.state.experience.forget(user.user_id)
    request.app.state.taste.forget(user.user_id)
    request.app.state.devices.forget(user.user_id)


def this_device(request):
    return client_info(request.headers).get("device_id")


@router.get("/v1/devices")
async def devices(request: Request):
    """Your devices: what each is playing, or what it last played if it went offline."""
    return await request.app.state.devices.overview(await who(request), this_device(request))


@router.websocket("/v1/devices/socket")
async def devices_socket(websocket: WebSocket):
    """Pushes `{"type": "devices", ...GET /v1/devices...}` on connect and on every change."""
    try:
        identity = await websocket.app.state.jellyfin.identity(websocket)
    except HTTPException:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    await websocket.app.state.devices.hub.serve(
        websocket, identity, client_info(websocket.headers).get("device_id"))


@router.get("/v1/devices/{device_id}/queue")
async def device_queue(request: Request, device_id: str = PathParam(pattern=DEVICE_ID),
                       limit: int = Query(100, ge=1, le=500)):
    """The queue the server recorded for a device, from 10 tracks before the current one."""
    return await request.app.state.devices.queue(await who(request), device_id, limit)


@router.delete("/v1/devices/{device_id}", status_code=204)
async def forget_device(request: Request, device_id: str = PathParam(pattern=DEVICE_ID)):
    """Forget a remembered offline device (409 while it is online)."""
    await request.app.state.devices.remove(await who(request), device_id)


@router.post("/v1/devices/transfer")
async def transfer(request: Request, body: Transfer):
    """Move the queue and position to another device and stop the old one.

    Without `from`, moves the account's `last_state` (see GET /v1/devices): what is
    playing; failing that, what played last, even from an offline or stopped device, or
    from the target itself. Shuffle and repeat go along.
    """
    return await request.app.state.devices.transfer(await who(request), body.to, body.source,
                                                    this_device(request))


@router.post("/v1/devices/command")
async def command(request: Request, body: Command):
    return await request.app.state.devices.command(
        await who(request), body.device_id, body.action, position=body.position_seconds,
        volume=body.volume, item_ids=body.item_ids, start_index=body.start_index,
        on=body.on, mode=body.mode, index=body.index, current=this_device(request))


@router.post("/v1/playlists", status_code=201)
async def playlist(request: Request, body: Playlist):
    user = await who(request)
    for item_id in body.item_ids:
        valid_id(item_id)
    items = await request.app.state.jellyfin.hydrate(user, body.item_ids)
    if {key(i["Id"]) for i in items} != {key(i) for i in body.item_ids}:
        raise HTTPException(403, "Playlist contains unavailable items")
    if len({key(i) for i in body.item_ids}) != len(body.item_ids):
        raise HTTPException(422, "Playlist cannot contain duplicate item IDs")
    # Use Jellyfin's user token and preserve the caller's order. Never the indexer's credentials.
    result = await request.app.state.jellyfin.request("POST", "/Playlists", user, json={
        "Name": body.name, "Ids": body.item_ids, "UserId": user.user_id,
        "MediaType": "Audio", "IsPublic": False,
    })
    if result.get("Id") and body.library_id is not None:
        libraries.claim_playlist(request.app.state.catalogue, user.user_id, result["Id"],
                                 body.library_id)
    return {"playlist_id": result.get("Id"), "count": len(body.item_ids)}


@router.get("/v1/libraries")
async def music_libraries(request: Request):
    """The music libraries as of the last sync: `{"libraries": [{id, name, tracks}]}`."""
    await who(request)
    return {"libraries": libraries.known(request.app.state.catalogue)}


class TrackIds(Input):
    ids: ID_LIST = Field(min_length=1, max_length=1000)


@router.post("/v1/tracks/libraries")
async def track_libraries(request: Request, body: TrackIds):
    """Which music library each song is in, as of the last sync: `{"libraries": {item_id:
    library_id}}`. A song in no known library is left out."""
    await who(request)
    return {"libraries": libraries.tracks(request.app.state.catalogue, body.ids)}


@router.get("/v1/playlists/libraries")
async def playlist_libraries(request: Request):
    """Which library each of your playlists belongs to: `{"libraries": {playlist_id:
    library_id}}` ("" = made in All Libraries). With a library selected, show only its
    playlists; with All Libraries, show every playlist. A playlist missing here is new: show
    it until the next call places it."""
    user = await who(request)
    state = request.app.state
    return {"libraries": await libraries.playlist_libraries(state.catalogue, state.jellyfin,
                                                            user)}


@router.get("/v1/playlists/activity")
async def playlist_activity(request: Request):
    """When you last played or changed each playlist, merged across your devices:
    `{"activity": {playlist_id: {last_played, last_updated, etag}}}` (times in ms)."""
    user = await who(request)
    return {"activity": request.app.state.experience.playlist_activity(user.user_id)}


@router.post("/v1/playlists/activity")
async def record_playlist_activity(request: Request, body: PlaylistActivity):
    """Merge a device's playlist activity (one entry or a batch). Newer times win, so an
    older device never overwrites a newer value. Returns the merged activity."""
    user = await who(request)
    experience = request.app.state.experience
    experience.record_playlist_activity(
        user.user_id, {key: entry.model_dump() for key, entry in body.activity.items()})
    return {"activity": experience.playlist_activity(user.user_id)}


LIBRARY_QUERY = Query(None, pattern=r"^[A-Za-z0-9_-]{1,128}$")


@router.get("/v1/radios")
async def radio_stations(request: Request, library_id: str | None = LIBRARY_QUERY):
    """Radios you played, merged across your devices, newest first:
    `{"radios": [{key, title, kind, query, tags, steering, mine, image_id, library_id,
    last_played, removed}]}`. One whose `removed` is newer than `last_played` was removed:
    hide it. With `library_id`, only radios made in that library; without, every radio
    (All Libraries). A radio's `library_id` is where it was made ("" = All Libraries)."""
    user = await who(request)
    state = request.app.state
    await libraries.resolve_radios(state.catalogue, state.jellyfin, user)
    return {"radios": state.experience.radio_stations(user.user_id, library_id)}


@router.post("/v1/radios")
async def record_radio_stations(request: Request, body: RadioStations,
                                library_id: str | None = LIBRARY_QUERY):
    """Merge a device's radios (played or removed), each in the library it was made in
    (`library_id`, "" = All Libraries). Newer times win. Returns the merge, filtered like
    GET."""
    user = await who(request)
    experience = request.app.state.experience
    experience.record_radio_stations(user.user_id, [r.model_dump() for r in body.radios])
    return {"radios": experience.radio_stations(user.user_id, library_id)}


@router.get("/v1/admin/status")
async def admin_status(request: Request):
    await who(request, admin=True)
    state = request.app.state
    provider = {"configured": state.audiomuse.configured, "reachable": False}
    if state.audiomuse.configured:
        try:
            provider["models"] = await state.audiomuse.status()
            provider["reachable"] = True
            provider["task"] = await state.audiomuse.task(
                state.catalogue.status()["tracks"])
            provider["history"] = state.catalogue.record_audiomuse(provider["task"])
            # Exact coverage from per-track checks; AudioMuse's own totals don't match the library.
            provider["coverage"] = activity_log.audiomuse_coverage(state.catalogue)
            if provider["task"]:
                activity_log.record_audiomuse_count(state.catalogue,
                                                    provider["task"].get("songs_analyzed"))
        except ProviderUnavailable:
            provider["error"] = "AudioMuse is unavailable, unauthorized or not initialized"
    return {"catalogue": state.catalogue.status(), "acoustic": state.acoustic.status(),
            "audiomuse": provider, "indexing_configured": state.settings.indexing_configured,
            "path_mapping_count": len(state.acoustic.path_map),
            "music_libraries": state.acoustic.libraries(),
            "schedule": schedule(state)}


@router.get("/v1/admin/activity")
async def admin_activity(request: Request, days: Annotated[int, Query(ge=1, le=31)] = 7):
    """Analysis progress per 15 minutes (added, analysed, failed) and what runs right now."""
    await who(request, admin=True)
    state = request.app.state
    sync = (state.catalogue.status().get("last_run") or {}).get("state") == "running"
    acoustic = state.acoustic.status()
    local = ((acoustic.get("last_run") or acoustic.get("last") or {}).get("state") == "running")
    rate = state.acoustic.progress.rate() if local and state.acoustic.progress else None
    with state.catalogue.db() as db:
        task = db.execute("SELECT status FROM audiomuse_tasks ORDER BY last_seen DESC LIMIT 1"
                          ).fetchone()
    muse = bool(task and str(task[0] or "").upper() in activity_log.ACTIVE)
    data = activity_log.progress(state.catalogue, days, running={
        "sync": sync, "local": local, "audiomuse": muse,
        "local_rate": rate * 3600 if rate is not None else None})
    # Pending right now, from live counts (the chart's line is sampled every few minutes).
    tracks = state.catalogue.status()["tracks"]
    data["now"]["tracks"] = tracks
    coverage = activity_log.audiomuse_coverage(state.catalogue, 0)
    covered = coverage["known"] if coverage["complete"] else None
    with state.catalogue.db() as db:
        activity_log.ensure_tables(db)
        if covered is None and state.audiomuse.configured:
            covered = activity_log.latest_audiomuse_done(db)  # still checking new tracks
        now = datetime.now(timezone.utc)
        covered = activity_log.RunCredit(db, now)(now.timestamp(), covered, tracks)
    data["now"]["audiomuse"]["covered"] = covered
    data["now"]["audiomuse"]["checked"] = coverage["checked"]
    held = state.acoustic.held_count()
    data["now"]["pending"] = activity_log.pending_counts(
        tracks, acoustic["analyzed"] + held if state.acoustic.available else None, covered)
    data["now"]["pending"]["failed"] = held
    return data


def schedule(state):
    """When the catalogue syncs by itself, and what follows each sync."""
    hours = state.settings.sync_interval_hours
    due = state.catalogue.seconds_until_due(hours * 3600) if hours else None
    last_auto = state.catalogue.meta("audiomuse_auto_last")
    return {"sync_interval_hours": hours or None,
            "next_sync_seconds": max(0, due) if due is not None else None,
            "acoustic_after_sync": bool(state.settings.acoustic_auto_analysis),
            "audiomuse_after_sync": state.catalogue.meta("audiomuse_after_sync") == "1",
            "audiomuse_auto_last": json.loads(last_auto) if last_auto else None}


class AdminSettings(Input):
    audiomuse_after_sync: bool


@router.put("/v1/admin/settings")
async def admin_settings(body: AdminSettings, request: Request):
    """Settings an administrator changes from the dashboard."""
    await who(request, admin=True)
    value = "1" if body.audiomuse_after_sync else "0"
    request.app.state.catalogue.set_meta("audiomuse_after_sync", value)
    return schedule(request.app.state)


@router.post("/v1/admin/catalogue/cancel")
async def cancel_catalogue(request: Request):
    await who(request, admin=True)
    return {"cancelled": await request.app.state.catalogue.cancel()}


@router.post("/v1/admin/acoustic/start", status_code=202)
async def start_acoustic(request: Request):
    await who(request, admin=True)
    acoustic = request.app.state.acoustic
    if not acoustic.available:
        raise HTTPException(503, "Configure MUSIC_PATH_MAP and install FFmpeg first")
    if not request.app.state.catalogue.status()["tracks"]:
        raise HTTPException(409, "Sync the Jellyfin catalogue first")
    run_id = acoustic.start()
    if run_id is None:
        raise HTTPException(409, "Acoustic analysis is already running")
    return {"run_id": run_id, "state": "running", "kind": "acoustic_not_neural"}


@router.get("/v1/admin/acoustic/failures")
async def acoustic_failures(request: Request):
    """Files local analysis failed on, why, and that they wait for a retry."""
    await who(request, admin=True)
    return {"failures": request.app.state.acoustic.failures()}


class RetryRequest(Input):
    item_ids: Annotated[list[Annotated[str, Field(min_length=1, max_length=64)]] | None,
                        Field(max_length=1000)] = None  # None = every held failure


@router.post("/v1/admin/acoustic/retry", status_code=202)
async def retry_acoustic(body: RetryRequest, request: Request):
    """Release held failures and analyse them again (the only way failed files are retried)."""
    await who(request, admin=True)
    acoustic = request.app.state.acoustic
    if not acoustic.available:
        raise HTTPException(503, "Configure MUSIC_PATH_MAP and install FFmpeg first")
    if acoustic.task and not acoustic.task.done():
        raise HTTPException(409, "Local analysis is running; retry when it has finished")
    return acoustic.retry(body.item_ids)


class DeleteFailedRequest(Input):
    item_ids: Annotated[list[Annotated[str, Field(min_length=1, max_length=64)]],
                        Field(min_length=1, max_length=1000)]


@router.post("/v1/admin/acoustic/failures/delete")
async def delete_failed_files(body: DeleteFailedRequest, request: Request):
    """Delete failed files from disk (only files on the failure list, inside the music folders)."""
    await who(request, admin=True)
    acoustic = request.app.state.acoustic
    if acoustic.task and not acoustic.task.done():
        raise HTTPException(409, "Local analysis is running; delete when it has finished")
    return {"results": acoustic.delete_failed(body.item_ids)}


@router.post("/v1/admin/acoustic/cancel", status_code=202)
async def cancel_acoustic(request: Request):
    await who(request, admin=True)
    acoustic = request.app.state.acoustic
    acoustic.stopping = True
    return {"stopping": bool(acoustic.task and not acoustic.task.done()),
            "detail": "Stops after the bounded current-file operation"}


@router.post("/v1/admin/audiomuse/analysis", status_code=202)
async def start_neural(request: Request, body: Analysis):
    await who(request, admin=True)
    try:
        return await request.app.state.audiomuse.start(body.recent_albums)
    except ProviderUnavailable:
        raise HTTPException(503, "AudioMuse analysis could not be started") from None


# ---------------------------------------------------------------------- MĒDU FM

FM_ID = PathParam(pattern=r"^[0-9a-f]{32}$")


JellyfinId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]


class Source(Input):
    """One place a station's songs come from: a sound (`type` "vibe": `query`, `steering`,
    `size` songs), or Jellyfin playlists, artists, genres, albums or single songs (`type`
    "playlist", "artist", "genre", "album", "song": their `ids`)."""
    type: Literal["vibe", "playlist", "artist", "genre", "album", "song"]
    query: str = Field(default="", max_length=500)
    steering: list[Steer] = Field(default_factory=list, max_length=10)
    size: int = Field(default=40, ge=5, le=200)
    ids: list[JellyfinId] = Field(default_factory=list, max_length=50)

    def settings(self):
        if self.type == "vibe":
            if not self.query:
                raise HTTPException(422, "Describe the station's sound.")
            return {"type": "vibe", "query": self.query, "size": self.size,
                    "steering": [term.model_dump() for term in self.steering]}
        if not self.ids:
            raise HTTPException(422, f"Pick at least one {self.type}.")
        return {"type": self.type, "ids": list(dict.fromkeys(self.ids))}


class Station(Input):
    """An FM station's settings. Its songs come from every one of `sources` together, each
    song once. `refresh_hours`: how often they are read again by themselves (0: never; left
    out: every day, and never for a station of single songs).

    A station of one source can still be sent the old way: `source` ("vibe", "playlist" or
    "song") with `query`, `steering` and `size`, `playlist_id`, or `item_id`."""
    name: str = Field(min_length=1, max_length=80)
    frequency: str = Field(default="", max_length=12)  # shown on the dial, as "98.3"
    description: str = Field(default="", max_length=300)
    sources: list[Source] = Field(default_factory=list, max_length=20)
    order: Literal["shuffle", "in_order"] = "shuffle"
    library_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,128}$")
    refresh_hours: int | None = Field(default=None, ge=0, le=24 * 365)
    source: Literal["vibe", "playlist", "song"] = "vibe"
    query: str = Field(default="", max_length=500)
    steering: list[Steer] = Field(default_factory=list, max_length=10)
    size: int = Field(default=40, ge=5, le=200)
    playlist_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,128}$")
    item_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,128}$")

    def settings(self):
        sources = self.sources
        if not sources:
            pick = self.playlist_id if self.source == "playlist" else self.item_id
            sources = [Source(type=self.source, query=self.query, steering=self.steering,
                              size=self.size, ids=[pick] if pick else [])]
        data = {name: getattr(self, name) for name in (
            "name", "frequency", "description", "order", "library_id", "refresh_hours")}
        data["sources"] = [source.settings() for source in sources]
        if all(source.type == "song" for source in sources):
            data["refresh_hours"] = 0
        elif self.refresh_hours is None:
            data["refresh_hours"] = DEFAULT_REFRESH_HOURS
        return data


@router.get("/v1/fm")
async def fm_stations(request: Request):
    """The FM stations you can hear, each with what's on air: `{"stations": [{id, name,
    frequency, description, source, order, library_id, songs, seconds, now: {item, start,
    seconds}, next: [...], server_time}], "server_time"}`. `source` is what the station is
    made from ("vibe", "playlist", "artist", "genre", "album", "song", or "mix" for several
    kinds). Times are milliseconds of server
    time: play `now.item` from `server_time - now.start`, then each of `next` at its
    `start`."""
    return await request.app.state.fm.listing(await who(request))


@router.get("/v1/fm/{station_id}")
async def fm_station(request: Request, station_id: str = FM_ID):
    """One station on air, with the next four songs (as GET /v1/fm)."""
    station = await request.app.state.fm.on_air(await who(request), station_id)
    if not station:
        raise HTTPException(404, "No such station")
    return station


@router.get("/v1/admin/fm")
async def fm_admin_list(request: Request):
    """Every station with its settings: each of `sources` with what its picks are called
    (`picks`) and how many songs it brought (`songs`), when the songs were last read (`read`)
    and will be read again (`next_refresh`, null: never), and the last refresh that failed,
    wholly or for some sources (`refresh_error`, `refresh_failed`). Times in milliseconds."""
    return request.app.state.fm.admin_list(await who(request, admin=True))


@router.post("/v1/admin/fm", status_code=201)
async def fm_create(request: Request, body: Station):
    return await request.app.state.fm.create(await who(request, admin=True), body.settings())


@router.put("/v1/admin/fm/{station_id}")
async def fm_update(request: Request, body: Station, station_id: str = FM_ID):
    return await request.app.state.fm.update(await who(request, admin=True), station_id,
                                             body.settings())


@router.post("/v1/admin/fm/{station_id}/refresh")
async def fm_refresh(request: Request, station_id: str = FM_ID):
    """Read the station's songs again (a playlist that changed, new songs for a sound)."""
    return await request.app.state.fm.refresh(await who(request, admin=True), station_id)


@router.delete("/v1/admin/fm/{station_id}", status_code=204)
async def fm_delete(request: Request, station_id: str = FM_ID):
    await who(request, admin=True)
    request.app.state.fm.delete(station_id)
