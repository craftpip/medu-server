import asyncio
import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi import Path as PathParam
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from . import libraries
from .audiomuse import ProviderUnavailable
from .dashboard import activity_payload, audiomuse_status, schedule, status_payload
from .devices import client_info
from .fm import DEFAULT_REFRESH_HOURS
from .jellyfin import key, valid_id
from .rj import CAST, ENGINES, LANGUAGES, LINK_KINDS, STYLES, decode, encode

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
                    "shuffle", "repeat", "queue_jump", "tune"]
    position_seconds: float | None = Field(default=None, ge=0, le=86400, allow_inf_nan=False)
    volume: int | None = Field(default=None, ge=0, le=100)
    item_ids: ID_LIST | None = Field(default=None, min_length=1, max_length=200)
    start_index: int = Field(default=0, ge=0)
    on: bool | None = None
    mode: Literal["off", "all", "one"] | None = None
    index: int | None = Field(default=None, ge=0)   # queue_jump: a queue index (see /queue)
    station_id: str | None = Field(default=None, min_length=1, max_length=64)   # tune: an FM station


class Analysis(Input):
    recent_albums: int = Field(default=0, ge=0, le=100000)


async def who(request, *, admin=False):
    return await request.app.state.jellyfin.identity(request, admin=admin)


# The dashboard's pages each have a real URL; they all load the same page, which shows
# the one in the address bar.
DASHBOARD_PAGES = ("status", "discover", "fm", "voices", "ads", "music", "settings", "devices",
                   "data")


@router.get("/", include_in_schema=False)
async def dashboard():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


for _page in DASHBOARD_PAGES:
    router.add_api_route(f"/{_page}", dashboard, methods=["GET"], include_in_schema=False)
# A station's own page (its studio), and each of its tabs.
router.add_api_route("/fm/{station}", dashboard, methods=["GET"], include_in_schema=False)
router.add_api_route("/fm/{station}/{tab}", dashboard, methods=["GET"], include_in_schema=False)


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
    identity = await who(request)
    return await request.app.state.devices.overview(
        identity, request.app.state.devices.named(identity.user_id,
                                                  client_info(request.headers)))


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
        websocket, identity, websocket.app.state.devices.named(
            identity.user_id, client_info(websocket.headers)))


@router.websocket("/v1/dashboard/socket")
async def dashboard_socket(websocket: WebSocket):
    """The dashboard's pages, live (see dashboard.py): the page subscribes to the topics
    the view it shows needs and gets each again whenever it changes. Authenticates like the
    GETs (`?ApiKey=`); topics other than `devices` are for administrators only."""
    try:
        identity = await websocket.app.state.jellyfin.identity(websocket)
    except HTTPException:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    await websocket.app.state.dashboard.serve(websocket, identity)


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

    Without `from`, moves the account's `last_state` (see GET /v1/devices): what the active
    device plays or has paused now. With nothing active, nothing moves (409): another
    device's older music is never brought over. Shuffle and repeat go along.
    """
    return await request.app.state.devices.transfer(await who(request), body.to, body.source,
                                                    this_device(request))


@router.post("/v1/devices/command")
async def command(request: Request, body: Command):
    return await request.app.state.devices.command(
        await who(request), body.device_id, body.action, position=body.position_seconds,
        volume=body.volume, item_ids=body.item_ids, start_index=body.start_index,
        on=body.on, mode=body.mode, index=body.index, station=body.station_id,
        current=this_device(request))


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
    return status_payload(state, await audiomuse_status(state))


@router.get("/v1/admin/activity")
async def admin_activity(request: Request, days: Annotated[int, Query(ge=1, le=31)] = 7):
    """Analysis progress per 15 minutes (added, analysed, failed) and what runs right now."""
    await who(request, admin=True)
    return activity_payload(request.app.state, days)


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
        started = await request.app.state.audiomuse.start(body.recent_albums)
    except ProviderUnavailable:
        raise HTTPException(503, "AudioMuse analysis could not be started") from None
    request.app.state.dashboard.forget()  # open status pages hear of it at once
    return started


# ---------------------------------------------------------------------- MĒDU FM

FM_ID = PathParam(pattern=r"^[0-9a-f]{32}$")


JellyfinId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]


class Source(Input):
    """One place a station's songs come from: a sound (`type` "vibe": `query`, `steering`,
    `size` songs), songs that sound like some picks (`type` "like": `of` "song", "playlist",
    "artist", "genre" or "album", their `ids`, `size` songs, and with `include` the picks'
    own songs too), or Jellyfin playlists, artists, genres, albums or single songs (`type`
    "playlist", "artist", "genre", "album", "song": their `ids`)."""
    type: Literal["vibe", "like", "playlist", "artist", "genre", "album", "song"]
    of: Literal["song", "playlist", "artist", "genre", "album"] = "song"
    include: bool = False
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
        if self.type == "like":
            if not self.ids:
                raise HTTPException(422, f"Pick at least one {self.of} to sound like.")
            return {"type": "like", "of": self.of, "ids": list(dict.fromkeys(self.ids)),
                    "size": self.size, "include": self.include}
        if not self.ids:
            raise HTTPException(422, f"Pick at least one {self.type}.")
        return {"type": self.type, "ids": list(dict.fromkeys(self.ids))}


BED_CHOICE = r"^([a-z0-9_-]{0,40}|track:[a-z0-9_-]{1,40}/[^/\\\x00]{1,150})$"


class LinkMix(Input):
    """One kind of link, its own way; what is left out is as the station has it. `music`:
    the music under it ("none", a mood of the bed library, "track:<mood>/<file>")."""
    fade: int | None = Field(default=None, ge=0, le=12)  # the song before, under its start
    over: int | None = Field(default=None, ge=0, le=15)
    under: int | None = Field(default=None, ge=5, le=100)
    music: str = Field(default="", pattern=BED_CHOICE)


class CoHost(Input):
    """Another host on air with the RJ: links become a conversation between them."""
    name: str = Field(min_length=1, max_length=60)
    voice_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    persona: str = Field(default="", max_length=500)


class Jockey(Input):
    """A station's radio jockey: who they are, how they talk, the kinds of link they do, a
    link after every `every` songs, each `seconds` long, spoken in `voice_id`'s voice.
    `prompt`: the producer's brief for the show, which steers everything the RJ says (what
    to talk about, what to joke about, what to look up on the web for "news" links)."""
    enabled: bool = False
    name: str = Field(default="", max_length=60)
    style: Literal[tuple(STYLES)] = "classic"
    persona: str = Field(default="", max_length=500)
    prompt: str = Field(default="", max_length=4000)
    kinds: list[Literal[tuple(LINK_KINDS)]] = Field(
        default_factory=lambda: ["link", "that_was", "coming_up", "station_id", "time_check"],
        min_length=1, max_length=len(LINK_KINDS))
    every: int = Field(default=2, ge=1, le=6)
    seconds: int = Field(default=15, ge=6, le=60)
    voice_id: str = Field(default="", pattern=r"^[0-9a-f]{0,32}$")
    language: Literal[tuple(LANGUAGES)] = "English"
    cohosts: list[CoHost] = Field(default_factory=list, max_length=2)
    music: bool = True
    music_style: str = Field(default="", max_length=500)
    ident_voice_id: str = Field(default="", pattern=r"^[0-9a-f]{0,32}$")
    bed_mood: str = Field(default="", pattern=BED_CHOICE)
    # Per kind of link: seconds its last words go over the start of the next song, and the
    # song's level under them (percent). A kind left out is as the station has it.
    mix: dict[Literal[tuple(LINK_KINDS)], LinkMix] = Field(default_factory=dict)


class StationAds(Input):
    """A station's ad breaks: after every `every` songs, `per_break` of its own ads (see
    /v1/admin/fm/{id}/ads), and any it picks from the older shared library (`ids`). Its ads
    are spoken in `voice_id`'s voice (else the RJ's) and sound like `style`, on top of the
    show prompt."""
    enabled: bool = False
    voice_id: str = Field(default="", pattern=r"^[0-9a-f]{0,32}$")
    style: str = Field(default="", max_length=2000)
    every: int = Field(default=4, ge=1, le=12)
    per_break: int = Field(default=2, ge=1, le=3)
    ids: list[Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]] = Field(
        default_factory=list, max_length=100)


class Station(Input):
    """A radio station's settings. Its songs come from every one of `sources` together, each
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
    # The mix. `crossfade`: seconds a song's end plays under the start of what follows (a
    # song fades in over it; the hosts or an ad start at full level). `talk_over`: seconds
    # the hosts go on talking over the start of the next song, which plays at `talk_under`
    # percent of its level meanwhile and then comes up.
    crossfade: int = Field(default=0, ge=0, le=12)
    # Seconds a song's end plays under the start of anything that isn't a song: the hosts,
    # an ad, a jingle (left out: `crossfade`, which is then for everything).
    talk_fade: int | None = Field(default=None, ge=0, le=12)
    talk_over: int = Field(default=0, ge=0, le=15)
    talk_under: int = Field(default=35, ge=5, le=100)
    source: Literal["vibe", "playlist", "song"] = "vibe"
    query: str = Field(default="", max_length=500)
    steering: list[Steer] = Field(default_factory=list, max_length=10)
    size: int = Field(default=40, ge=5, le=200)
    playlist_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,128}$")
    item_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,128}$")
    rj: Jockey = Field(default_factory=Jockey)
    ads: StationAds = Field(default_factory=StationAds)

    def settings(self):
        sources = self.sources
        if not sources:
            pick = self.playlist_id if self.source == "playlist" else self.item_id
            sources = [Source(type=self.source, query=self.query, steering=self.steering,
                              size=self.size, ids=[pick] if pick else [])]
        data = {name: getattr(self, name) for name in (
            "name", "frequency", "description", "order", "library_id", "refresh_hours",
            "crossfade", "talk_fade", "talk_over", "talk_under")}
        data["sources"] = [source.settings() for source in sources]
        data["rj"] = self.rj.model_dump()
        data["ads"] = self.ads.model_dump()
        data["ads"]["ids"] = list(dict.fromkeys(self.ads.ids))
        if all(source.type == "song" for source in sources):
            data["refresh_hours"] = 0
        elif self.refresh_hours is None:
            data["refresh_hours"] = DEFAULT_REFRESH_HOURS
        return data


# ---------------------------------------------------------------------- FM: AI (RJ and ads)

class Connection(Input):
    url: str = Field(default="", max_length=500, pattern=r"^(https?://\S+)?$")
    model: str = Field(default="", max_length=200)
    key: str = Field(default="", max_length=500)
    clear_key: bool = False


class ComfyConnection(Input):
    url: str = Field(default="", max_length=500, pattern=r"^(https?://\S+)?$")
    keep_loaded: bool = True
    engine: Literal["", *ENGINES] = ""  # the voice model new voices are made with


class SearchConnection(Input):
    provider: Literal["", "navigator", "searxng", "brave"] = ""
    url: str = Field(default="", max_length=500, pattern=r"^(https?://\S+)?$")
    key: str = Field(default="", max_length=500)
    clear_key: bool = False


class AISettings(Input):
    """How MĒDU Radio reaches its AI: `llm`, an OpenAI-compatible server (address, model, key)
    that writes what the RJ says and the ads; `comfyui`, which speaks it; `search`, the web
    search that ads (and artist stories) can use. A key left empty keeps the stored one."""
    llm: Connection | None = None
    comfyui: ComfyConnection | None = None
    search: SearchConnection | None = None


@router.get("/v1/admin/fm/ai")
async def fm_ai(request: Request):
    """The AI settings (keys only as `key_set`), the voices, and the choices there are."""
    await who(request, admin=True)
    data = request.app.state.ai.public()
    drafts = {v["id"] for v in request.app.state.ai.settings()["voices"] if v.get("draft")}
    languages = {v["id"]: v.get("language") for v in request.app.state.ai.settings()["voices"]}
    data["voices"] = [{**v, "language": languages.get(v["id"]) or "English"}
                      for v in data["voices"] if v["id"] not in drafts]
    return data


@router.put("/v1/admin/fm/ai")
async def fm_ai_save(request: Request, body: AISettings):
    await who(request, admin=True)
    return request.app.state.ai.save(body.model_dump(exclude_none=True))


@router.get("/v1/admin/fm/ai/requests")
async def fm_ai_requests(request: Request, service: str = "", limit: int = 200):
    """Every request made to ComfyUI, the language model and the web search, newest first."""
    await who(request, admin=True)
    return request.app.state.ai.requests(service, limit)


@router.delete("/v1/admin/fm/ai/requests", status_code=204)
async def fm_ai_requests_clear(request: Request):
    await who(request, admin=True)
    request.app.state.ai.forget_requests()


@router.get("/v1/admin/fm/ai/found")
async def fm_ai_found(request: Request):
    """What the connections offer right now, read from them: the language model server's
    models, and the speech models ComfyUI has (which of them MĒDU can use)."""
    await who(request, admin=True)
    ai = request.app.state.ai

    async def ask(read):
        try:
            return await read(), ""
        except HTTPException as error:
            return None, str(error.detail)

    (models, llm_error), (speech, comfy_error) = await asyncio.gather(
        ask(ai.llm_models), ask(ai.models))
    return {"llm": {"models": models or [], "error": llm_error},
            "comfyui": {**(speech or {"engines": [], "others": [], "recommended": None}),
                        "error": comfy_error}}


@router.post("/v1/admin/fm/ai/check")
async def fm_ai_check(request: Request):
    """Try each connection: the speech models ComfyUI has (and which MĒDU recommends), a
    word from the language model, a web search."""
    await who(request, admin=True)
    return await request.app.state.ai.check()


class Voice(Input):
    """A voice for an RJ or for ads, designed from `description` with `engine`."""
    name: str = Field(min_length=1, max_length=60)
    description: str = Field(min_length=10, max_length=1000)
    engine: Literal[tuple(ENGINES)] = "qwen"
    language: Literal[tuple(LANGUAGES)] = "English"


VOICE_ID = PathParam(pattern=r"^[0-9a-f]{32}$")


@router.post("/v1/admin/fm/voices", status_code=201)
async def fm_voice_create(request: Request, body: Voice):
    """Design a new voice in ComfyUI (this takes from a few seconds to a couple of minutes
    when the model has to load). Its sample is at `/v1/admin/fm/voices/{id}/audio`."""
    await who(request, admin=True)
    return await request.app.state.ai.make_voice(**body.model_dump())


class VoiceTake(Input):
    """A take of a voice to listen to before keeping it: `text` is what it says."""
    description: str = Field(min_length=10, max_length=1000)
    engine: Literal[tuple(ENGINES)] = "qwen"
    language: Literal[tuple(LANGUAGES)] = "English"
    text: str | None = Field(default=None, min_length=8, max_length=400)
    # Whose take it is: the id of the voice being changed, the ready-made RJ being added,
    # or "" for a new voice. Each has its own takes.
    of: str = Field(default="", pattern=r"^([0-9a-f]{32}|[a-z]{0,20})$")


class VoiceKeep(Input):
    """Keep a take: as a new voice called `name`, or as the new sound of the voice `into`
    (which keeps its id, so stations using it follow)."""
    take: str = Field(pattern=r"^[0-9a-f]{32}$")
    name: str = Field(min_length=1, max_length=60)
    into: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    cast: str = Field(default="", pattern=r"^[a-z]{0,20}$")  # the ready-made RJ it is


class VoiceLine(Input):
    text: str = Field(min_length=2, max_length=400)


TAKES_KEPT = 30


def drop_takes(ai, of="", room=1):
    """Takes are kept, the newest `TAKES_KEPT` for each voice, to choose between: the
    oldest go to leave `room` for new ones."""
    takes = sorted((v for v in ai.settings()["voices"]
                    if v.get("draft") and v.get("of", "") == of),
                   key=lambda v: v.get("created") or 0)
    for voice in takes[:max(0, len(takes) + room - TAKES_KEPT)]:
        ai.delete_voice(voice["id"])


@router.get("/v1/admin/fm/voices/takes")
async def fm_voice_takes(
        request: Request, of: str = Query("", pattern=r"^([0-9a-f]{32}|[a-z]{0,20})$"),
        everything: bool = Query(False, alias="all")):
    """The takes generated for a voice (`of`: its id, a ready-made RJ's key, or "" for a
    new voice) and not saved, newest first (the last 30 of each are kept); with `all`, the
    takes of every voice. Each says where it came from (`of`, `from`), can be heard at
    `/v1/admin/fm/voices/{id}/audio` and kept with `/voices/keep`."""
    await who(request, admin=True)
    ai = request.app.state.ai
    voices = ai.settings()["voices"]
    names = {v["id"]: v.get("name") for v in voices if not v.get("draft")}
    takes = [v for v in voices if v.get("draft") and v.get("ready")
             and (everything or v.get("of", "") == of)]
    takes.sort(key=lambda v: v.get("created") or 0, reverse=True)

    def origin(take):
        made_for = take.get("of", "")
        if made_for in names:
            return names[made_for]
        if made_for in CAST:
            return f"{CAST[made_for][0]} (ready-made)"
        return "A new voice" if not made_for else "A voice since deleted"
    return {"takes": [{**ai._voice_out(v), "language": v.get("language") or "English",
                       "of": v.get("of", ""), "from": origin(v)} for v in takes],
            "kept": TAKES_KEPT}


@router.delete("/v1/admin/fm/voices/takes/{voice_id}", status_code=204)
async def fm_voice_take_delete(request: Request, voice_id: str = VOICE_ID):
    await who(request, admin=True)
    ai = request.app.state.ai
    take = ai.voice(voice_id)
    if not take or not take.get("draft"):
        raise HTTPException(404, "No such take")
    ai.delete_voice(voice_id)


@router.post("/v1/admin/fm/voices/take", status_code=201)
async def fm_voice_take(request: Request, body: VoiceTake):
    """Design a take of a voice to listen to; nothing is kept until it is saved with
    `/voices/keep`. Earlier takes stay (see `/voices/takes`). Its sample is at
    `/v1/admin/fm/voices/{id}/audio`."""
    await who(request, admin=True)
    ai = request.app.state.ai
    drop_takes(ai, body.of)
    made = await ai.make_voice("Take", body.description, body.engine, body.language,
                               text=body.text)
    voice = ai.voice(made["id"])
    voice["draft"], voice["of"] = True, body.of
    ai._put_voice(voice)
    return made


@router.post("/v1/admin/fm/voices/clone")
async def fm_voice_clone(request: Request, said: str = Query("", max_length=600),
                         engine: Literal["voxcpm", "qwen", "chatterbox", "chatterbox_turbo"] = "qwen",
                         language: Literal[tuple(LANGUAGES)] = "English",
                         of: str = Query("", pattern=r"^([0-9a-f]{32}|[a-z]{0,20})$")):
    """A take cloned from a recording of someone speaking: the file as the request body.
    `said`: the words in it, when known. Kept with `/voices/keep`, like a designed take."""
    await who(request, admin=True)
    data = await request.body()
    if not data or len(data) > 50 * 1024 * 1024:
        raise HTTPException(422, "Send an audio file of up to 50 MB.")
    ai = request.app.state.ai
    drop_takes(ai, of)
    made = await ai.clone_voice("Take", data, said, engine, language)
    voice = ai.voice(made["id"])
    voice["draft"], voice["of"] = True, of
    ai._put_voice(voice)
    return made


@router.post("/v1/admin/fm/voices/keep")
async def fm_voice_keep(request: Request, body: VoiceKeep):
    await who(request, admin=True)
    ai = request.app.state.ai
    take = ai.voice(body.take)
    if not take or not take.get("draft") or not take.get("ready"):
        raise HTTPException(404, "That take is gone: generate it again.")
    if body.into:
        old = ai.voice(body.into)
        if not old or old.get("draft"):
            raise HTTPException(404, "No such voice")
        # A copy: the take stays among the takes, to go back to.
        folder = ai.audio_dir / "voices"
        shutil.copyfile(folder / f"{take['id']}.mp3", folder / f"{old['id']}.mp3")
        kept = {**take, "id": old["id"], "created": old.get("created"),
                "cast": old.get("cast", ""), "name": body.name, "draft": False}
        ai._put_voice(kept)
    else:
        kept = {**take, "name": body.name, "draft": False}
        if body.cast in CAST:
            kept["cast"] = body.cast
        ai._put_voice(kept)
    return ai._voice_out(kept)


class VoiceEngine(Input):
    engine: Literal["voxcpm", "qwen", "chatterbox", "chatterbox_turbo"]


@router.post("/v1/admin/fm/voices/engine")
async def fm_voices_engine(request: Request, body: VoiceEngine):
    """Every voice made so far speaks with this voice model from now on (its own sound
    stays: both models speak from the voice's reference clip). `{"changed": n}`."""
    await who(request, admin=True)
    return {"changed": request.app.state.ai.switch_voices(body.engine)}


class VoiceName(Input):
    name: str = Field(min_length=1, max_length=60)


@router.patch("/v1/admin/fm/voices/{voice_id}")
async def fm_voice_rename(request: Request, body: VoiceName, voice_id: str = VOICE_ID):
    await who(request, admin=True)
    ai = request.app.state.ai
    voice = ai.voice(voice_id)
    if not voice or voice.get("draft"):
        raise HTTPException(404, "No such voice")
    voice["name"] = body.name
    ai._put_voice(voice)
    return ai._voice_out(voice)


@router.post("/v1/admin/fm/voices/{voice_id}/duplicate", status_code=201)
async def fm_voice_duplicate(request: Request, voice_id: str = VOICE_ID):
    """A copy of the voice, sounding the same, to change without touching the first."""
    await who(request, admin=True)
    ai = request.app.state.ai
    voice = ai.voice(voice_id)
    if not voice or voice.get("draft") or not voice.get("ready"):
        raise HTTPException(404, "No such voice")
    copy = {**voice, "id": uuid.uuid4().hex, "name": f"{voice['name']} copy"[:60],
            "cast": "", "created": int(datetime.now(timezone.utc).timestamp() * 1000)}
    folder = ai.audio_dir / "voices"
    shutil.copyfile(folder / f"{voice_id}.mp3", folder / f"{copy['id']}.mp3")
    ai._put_voice(copy)
    return ai._voice_out(copy)


@router.post("/v1/admin/fm/voices/{voice_id}/say")
async def fm_voice_say(request: Request, body: VoiceLine, voice_id: str = VOICE_ID):
    """Hear the voice (or a take) say a line: the audio."""
    await who(request, admin=True)
    ai = request.app.state.ai
    voice = ai.voice(voice_id)
    if not voice or not voice.get("ready"):
        raise HTTPException(404, "No such voice")
    audio = await ai.speak(voice, body.text, voice.get("language") or "English")
    path = ai.audio_dir / "voices" / f"say-{voice_id}.mp3"
    pcm = await asyncio.to_thread(decode, ai.ffmpeg, audio)
    await asyncio.to_thread(encode, ai.ffmpeg, pcm, path)
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


RJ_ID = PathParam(pattern=r"^[0-9a-f]{32}$")


class RJBody(Input):
    name: str = Field(min_length=1, max_length=60)
    voice_id: str = Field("", max_length=64)
    persona: str = Field("", max_length=500)
    style: str = Field("classic", max_length=24)
    language: str = Field("English", max_length=40)


class RJHear(RJBody):
    text: str = Field("", max_length=400)


def rj_checked(ai, body):
    """An RJ's settings as stored: its style, language and voice must exist."""
    if body.style not in STYLES:
        raise HTTPException(422, "No such style")
    if body.language not in LANGUAGES:
        raise HTTPException(422, "No such language")
    if body.voice_id:
        voice = ai.voice(body.voice_id)
        if not voice or voice.get("draft") or not voice.get("ready"):
            raise HTTPException(422, "Pick a voice that is made and saved")
    return {"name": body.name.strip(), "voice_id": body.voice_id, "persona": body.persona.strip(),
            "style": body.style, "language": body.language}


def put_rjs(ai, change):
    data = ai.settings()
    data["rjs"] = change(list(data.get("rjs") or []))
    ai._store(data)


@router.post("/v1/admin/fm/rjs", status_code=201)
async def fm_rj_create(request: Request, body: RJBody):
    """A radio jockey made on its own: a name, a voice and who they are. Stations pick one."""
    await who(request, admin=True)
    ai = request.app.state.ai
    made = {**rj_checked(ai, body), "id": uuid.uuid4().hex,
            "created": int(datetime.now(timezone.utc).timestamp() * 1000)}
    put_rjs(ai, lambda rjs: [*rjs, made])
    return made


@router.put("/v1/admin/fm/rjs/{rj_id}")
async def fm_rj_change(request: Request, body: RJBody, rj_id: str = RJ_ID):
    await who(request, admin=True)
    ai = request.app.state.ai
    old = next((r for r in ai.settings().get("rjs") or [] if r["id"] == rj_id), None)
    if not old:
        raise HTTPException(404, "No such RJ")
    kept = {**old, **rj_checked(ai, body)}
    put_rjs(ai, lambda rjs: [kept if r["id"] == rj_id else r for r in rjs])
    return kept


@router.delete("/v1/admin/fm/rjs/{rj_id}", status_code=204)
async def fm_rj_delete(request: Request, rj_id: str = RJ_ID):
    """Stations that picked this RJ keep what they copied: only the library entry goes."""
    await who(request, admin=True)
    ai = request.app.state.ai
    if not any(r["id"] == rj_id for r in ai.settings().get("rjs") or []):
        raise HTTPException(404, "No such RJ")
    put_rjs(ai, lambda rjs: [r for r in rjs if r["id"] != rj_id])


@router.post("/v1/admin/fm/rjs/hear")
async def fm_rj_hear(request: Request, body: RJHear):
    """Hear an RJ before saving them: `text`, or a few words of their own (written by the
    language model in character when there is one), in their voice and style. The words
    come back in `X-Line`."""
    await who(request, admin=True)
    ai = request.app.state.ai
    rj = rj_checked(ai, body)
    voice = ai.voice(rj["voice_id"]) if rj["voice_id"] else None
    if not voice:
        raise HTTPException(422, "Pick a voice for them first")
    text = body.text.strip()
    if not text and ai.ready()["writer"]:
        try:
            text = await ai.chat(
                "You write what a radio jockey says on air. Only the words spoken, nothing else: "
                "no stage directions, no quotes, no names before the line.",
                f"The RJ is {rj['name']}. Who they are: {rj['persona'] or 'a radio host'}. "
                f"Their delivery: {STYLES[rj['style']][1]} Write, in {rj['language']}, about 30 "
                "words of them greeting their listeners and saying what kind of show this is, "
                "fully in character.", max_tokens=400)
        except HTTPException:
            text = ""
    if not text:
        text = (f"Hey, this is {rj['name']}. Glad you're here. I've got something good lined "
                "up for you, so stay right where you are.")
    text = text[:400]
    audio = await ai.speak(voice, text, rj["language"], rj["style"])
    path = ai.audio_dir / "voices" / "rj-hear.mp3"
    pcm = await asyncio.to_thread(decode, ai.ffmpeg, audio)
    await asyncio.to_thread(encode, ai.ffmpeg, pcm, path)
    return FileResponse(path, media_type="audio/mpeg", headers={
        "Cache-Control": "no-store", "X-Line": quote(text)})


BED_MOOD = PathParam(pattern=r"^[a-z0-9][a-z0-9_-]{0,23}$")
BED_NAME = PathParam(min_length=1, max_length=140, pattern=r"^[^/\\]+\.mp3$")


class BedImport(Input):
    mood: str = Field(min_length=1, max_length=24)
    type: Literal["playlist", "album", "artist", "genre", "song", "library"]
    ids: list[str] = Field(min_length=1, max_length=50)
    limit: int = Field(100, ge=1, le=300)


class BedMove(Input):
    to: str = Field(min_length=1, max_length=24)


@router.get("/v1/admin/fm/beds")
async def fm_beds(request: Request):
    """The bed library: the music hosts and ads talk over, by mood (`moods`: each mood's
    tracks with their lengths), and `job`, the import under way or last run."""
    await who(request, admin=True)
    return await request.app.state.beds.listing()


@router.post("/v1/admin/fm/beds/import", status_code=202)
async def fm_beds_import(request: Request, body: BedImport):
    """Bring music in from Jellyfin, in the background: the songs of playlists, albums,
    artists, genres, single songs or whole libraries (a random `limit` of them if there
    are more), converted to MP3. Use music you may broadcast: royalty-free or your own."""
    return await request.app.state.beds.bring(
        await who(request, admin=True), body.mood, body.type, body.ids, body.limit)


@router.delete("/v1/admin/fm/beds/import", status_code=204)
async def fm_beds_import_stop(request: Request):
    await who(request, admin=True)
    request.app.state.beds.stop()


@router.post("/v1/admin/fm/beds/{mood}", status_code=201)
async def fm_beds_upload(request: Request, mood: str = BED_MOOD,
                         name: str = Query("", max_length=200)):
    """Add a track to a mood: the audio file as the request body, `name` its file name."""
    await who(request, admin=True)
    data = await request.body()
    if not data or len(data) > 100 * 1024 * 1024:
        raise HTTPException(422, "Send an audio file of up to 100 MB.")
    return await request.app.state.beds.upload(mood, name, data)


@router.delete("/v1/admin/fm/beds/{mood}", status_code=204)
async def fm_beds_mood_delete(request: Request, mood: str = BED_MOOD):
    """Remove a mood and all its tracks."""
    await who(request, admin=True)
    request.app.state.beds.delete(mood)


@router.get("/v1/admin/fm/beds/{mood}/{name}")
async def fm_beds_file(request: Request, mood: str = BED_MOOD, name: str = BED_NAME):
    await who(request, admin=True)
    return FileResponse(request.app.state.beds.file(mood, name), media_type="audio/mpeg")


@router.put("/v1/admin/fm/beds/{mood}/{name}", status_code=204)
async def fm_beds_move(request: Request, body: BedMove, mood: str = BED_MOOD,
                       name: str = BED_NAME):
    """Move a track to another mood."""
    await who(request, admin=True)
    request.app.state.beds.move(mood, name, body.to)


@router.delete("/v1/admin/fm/beds/{mood}/{name}", status_code=204)
async def fm_beds_delete(request: Request, mood: str = BED_MOOD, name: str = BED_NAME):
    await who(request, admin=True)
    request.app.state.beds.delete(mood, name)


@router.get("/v1/admin/fm/voices/cast")
async def fm_voice_cast(request: Request):
    """Ready-made RJ voices for different shows, and which of them are already made."""
    await who(request, admin=True)
    made = {v.get("cast"): v["id"] for v in request.app.state.ai.settings()["voices"]
            if v.get("cast")}
    return {"cast": [{"key": key, "name": c[0], "role": c[1], "description": c[2],
                      "text": c[3], "persona": c[4], "voice_id": made.get(key)}
                     for key, c in CAST.items()]}


@router.post("/v1/admin/fm/voices/cast/{key}", status_code=201)
async def fm_voice_cast_make(request: Request, key: str = PathParam(pattern=r"^[a-z]{2,20}$")):
    """Make one of the ready-made RJ voices (designed in character)."""
    await who(request, admin=True)
    if key not in CAST:
        raise HTTPException(404, "No such voice in the cast")
    ai = request.app.state.ai
    existing = next((v for v in ai.settings()["voices"] if v.get("cast") == key), None)
    name, _, description, text, _ = CAST[key]
    engine = existing["engine"] if existing else ai.default_engine()
    return await ai.make_voice(name, description, engine if engine != "indic_parler" else "qwen",
                               voice_id=existing and existing["id"], text=text, cast=key)


@router.put("/v1/admin/fm/voices/{voice_id}")
async def fm_voice_remake(request: Request, body: Voice, voice_id: str = VOICE_ID):
    """Design the voice again (from its new description): links and ads already made keep
    the old voice."""
    await who(request, admin=True)
    if not request.app.state.ai.voice(voice_id):
        raise HTTPException(404, "No such voice")
    return await request.app.state.ai.make_voice(**body.model_dump(), voice_id=voice_id)


@router.delete("/v1/admin/fm/voices/{voice_id}", status_code=204)
async def fm_voice_delete(request: Request, voice_id: str = VOICE_ID):
    await who(request, admin=True)
    request.app.state.ai.delete_voice(voice_id)


@router.get("/v1/admin/fm/voices/{voice_id}/audio")
async def fm_voice_audio(request: Request, voice_id: str = VOICE_ID):
    await who(request, admin=True)
    return FileResponse(request.app.state.ai.voice_audio(voice_id), media_type="audio/mpeg")


class Sample(Input):
    kind: Literal[tuple(LINK_KINDS)] | None = None


@router.post("/v1/admin/fm/{station_id}/sample")
async def fm_sample(request: Request, body: Sample, station_id: str = FM_ID):
    """Write and speak a link for this station now, about what is on air: `{text, kind,
    audio}` (the audio's URL). Nothing goes on air."""
    identity = await who(request, admin=True)
    return await request.app.state.fm.sample(identity, station_id, body.kind)


@router.get("/v1/admin/fm/samples/{name}")
async def fm_sample_audio(request: Request,
                          name: str = PathParam(pattern=r"^[0-9a-f]{32}\.mp3$")):
    await who(request, admin=True)
    path = request.app.state.ai.audio_dir / "samples" / name
    if not path.is_file():
        raise HTTPException(404, "No such sample")
    return FileResponse(path, media_type="audio/mpeg")


class Ad(Input):
    """An ad: `kind` "ai" (`prompt` says what it is and how it sounds, funny or serious; with
    `web` the web is searched first, for its `keywords` in turn (or `query`, or a search the
    language model makes from the prompt); a new take is made every `every_hours` from the
    latest found, and the newest `keep` takes stay in rotation; `spot` "news" makes news
    items instead of ads), "script" (`text`, spoken as
    written, or polished by the language model with `rewrite`),
    "search" (`query` searched on the web, and a `brief`; the language model
    writes the ad from what is found, again every `refresh_days`) or "audio" (a file sent to
    `/v1/admin/fm/ads/{id}/audio`). Spoken in `voice_id`'s voice, about `seconds` long."""
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["ai", "script", "search", "audio"] = "ai"
    prompt: str = Field(default="", max_length=4000)
    web: bool = False
    text: str = Field(default="", max_length=2000)
    rewrite: bool = False
    query: str = Field(default="", max_length=300)
    brief: str = Field(default="", max_length=1000)
    voice_id: str = Field(default="", pattern=r"^[0-9a-f]{0,32}$")
    language: Literal[tuple(LANGUAGES)] = "English"
    seconds: int = Field(default=20, ge=10, le=60)
    # The music under it: "" as the station's hosts have it, "none", a mood of the bed
    # library, or "track:<mood>/<file>" for one track.
    music: str = Field(default="", pattern=BED_CHOICE)
    # How loud that music stays while the voice talks, percent of its level in the gaps
    # (0: automatic, ducked right down).
    music_level: int = Field(default=0, ge=0, le=100)
    refresh_days: int = Field(default=7, ge=0, le=365)
    every_hours: int | None = Field(default=None, ge=0, le=24 * 90)
    keywords: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list, max_length=30)
    keep: int = Field(default=1, ge=1, le=10)
    spot: Literal["ad", "news"] = "ad"
    enabled: bool = True


AD_ID = PathParam(pattern=r"^[0-9a-f]{32}$")


class TakeChoice(Input):
    action: Literal["use", "retire", "delete"]
    made: int = 0          # an ad's take: when it was made (ms)
    old: bool = False      # ... and whether it is one of the kept ones
    name: str = Field(default="", pattern=r"^[A-Za-z0-9._-]{0,80}$")  # a jingle's file


@router.get("/v1/admin/fm/ads")
async def fm_ads(request: Request):
    """The ad library: each ad with its `status` (new, ready, failed), the `script` it was
    made from, the web pages a search ad used (`sources`), its `length` in seconds."""
    await who(request, admin=True)
    return {"ads": request.app.state.breaks.ads()}


@router.post("/v1/admin/fm/ads", status_code=201)
async def fm_ad_create(request: Request, body: Ad):
    """A new ad; a written or search ad is made in the background (see its `status`)."""
    await who(request, admin=True)
    return request.app.state.breaks.create_ad(body.model_dump())


@router.put("/v1/admin/fm/ads/{ad_id}")
async def fm_ad_update(request: Request, body: Ad, ad_id: str = AD_ID):
    await who(request, admin=True)
    return request.app.state.breaks.update_ad(ad_id, body.model_dump())


@router.delete("/v1/admin/fm/ads/{ad_id}", status_code=204)
async def fm_ad_delete(request: Request, ad_id: str = AD_ID):
    await who(request, admin=True)
    request.app.state.breaks.delete_ad(ad_id)


@router.post("/v1/admin/fm/ads/{ad_id}/make", status_code=202)
async def fm_ad_make(request: Request, ad_id: str = AD_ID):
    """Make the ad again now: write it again (a search ad searches again) and speak it."""
    await who(request, admin=True)
    breaks = request.app.state.breaks
    breaks._ad(ad_id)
    breaks.make_ad(ad_id)
    return breaks.ad_out(breaks._ad(ad_id))


@router.post("/v1/admin/fm/ads/{ad_id}/audio")
async def fm_ad_upload(request: Request, ad_id: str = AD_ID):
    """An uploaded ad's audio: the file as the request body (any format FFmpeg reads)."""
    await who(request, admin=True)
    data = await request.body()
    if not data or len(data) > 50 * 1024 * 1024:
        raise HTTPException(422, "Send an audio file of up to 50 MB.")
    return await request.app.state.breaks.upload_ad(ad_id, data)


@router.get("/v1/admin/fm/ads/{ad_id}/audio")
async def fm_ad_audio(request: Request, ad_id: str = AD_ID,
                      take: int = Query(default=0, ge=0, le=40), old: bool = False):
    """A take of the ad (0: the newest); with `old`, one of its kept takes."""
    await who(request, admin=True)
    return FileResponse(request.app.state.breaks.ad_audio(ad_id, None, take, old),
                        media_type="audio/mpeg")


@router.post("/v1/admin/fm/ads/{ad_id}/takes")
async def fm_ad_take(request: Request, body: TakeChoice, ad_id: str = AD_ID):
    """Choose between an ad's takes (see the station's `…/ads/{id}/takes`)."""
    await who(request, admin=True)
    return request.app.state.breaks.ad_take(ad_id, None, body.action, body.made, body.old)


@router.get("/v1/time")
async def server_time(request: Request):
    """The server's clock, `{"time": ms}`: asked a few times in a row, a device works out
    how far its own clock is off (the answer with the shortest round trip is the truest),
    so every device plays a station at the same moment."""
    return {"time": int(request.app.state.fm.clock() * 1000)}


@router.get("/v1/fm")
async def fm_stations(request: Request):
    """The radio stations you can hear, each with what's on air: `{"stations": [{id, name,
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


@router.websocket("/v1/admin/fm/{station_id}/socket")
async def fm_socket(websocket: WebSocket, station_id: str):
    """A station's studio, live: pushes `{"type": "rundown" | "ads" | "music", "data": …}`
    (the same as the GETs) on connect and whenever one changes. Administrators only."""
    state = websocket.app.state
    try:
        identity = await state.jellyfin.identity(websocket, admin=True)
        state.fm._row(station_id)
    except HTTPException:
        await websocket.close(code=1008)
        return
    await websocket.accept()

    def plain(value):  # without the clocks that move by themselves
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items() if k not in ("now", "next_refresh")}
        return [plain(v) for v in value] if isinstance(value, list) else value

    seen = {}
    try:
        while True:
            fresh = {"rundown": await state.fm.pulse(station_id),
                     "ads": plain(state.breaks.ads()),
                     "music": plain(state.breaks.music(station_id))}
            for name, value in fresh.items():
                if seen.get(name) == value:
                    continue
                seen[name] = value
                data = (await state.fm.rundown(identity, station_id) if name == "rundown"
                        else {"ads": state.breaks.ads()} if name == "ads"
                        else state.breaks.music(station_id))
                await websocket.send_json({"type": name, "data": data})
            try:  # a second's wait, ended at once if the page goes away
                await asyncio.wait_for(websocket.receive_text(), 1.0)
            except asyncio.TimeoutError:
                pass
    except (WebSocketDisconnect, RuntimeError, HTTPException):
        pass


class StudioAction(Input):
    action: Literal["skip", "remove", "move", "play", "over"]
    item: str | None = Field(None, max_length=64)
    start: int | None = None
    by: int = Field(0, ge=-50, le=50)
    what: Literal["ad", "jingle", "song", "say", "talk"] | None = None
    ref: str | None = Field(None, max_length=64)
    text: str = Field("", max_length=2000)
    when: Literal["next"] = "next"
    duck: int = Field(30, ge=0, le=100)  # the station's level under what plays over it, %
    after: int = Field(60, ge=3, le=60)  # skip: what is on air ends this many seconds from now


@router.post("/v1/admin/fm/{station_id}/studio")
async def fm_studio(request: Request, body: StudioAction, station_id: str = FM_ID):
    """Run the station by hand, live. What plays within the next minute can't be changed.
    `skip` ends the item on air a minute from now; `remove` takes an upcoming entry (`item`,
    `start`) off; `move` moves it `by` places; `play` puts an `ad` (`ref` its id), a
    `jingle`, a `song` (`ref` its Jellyfin id) or words for the hosts to `say` (`text`) at
    the first place past the minute; `over` plays an `ad`, a `jingle` or words to `say` over
    what is on air a few seconds from now, the station at `duck` percent of its level
    underneath. Everyone tuned in follows. Returns the new rundown."""
    return await request.app.state.fm.studio(
        await who(request, admin=True), station_id, **body.model_dump())


@router.get("/v1/admin/fm/{station_id}/rundown")
async def fm_rundown(request: Request, station_id: str = FM_ID):
    """The station's schedule as it will air: `{station, entries: [{type: "song", "link" or
    "ad", start (ms, server time), seconds, ...}], server_time}`. A song has `title`,
    `artist`, `album`; a link its `kind` and `label`, `status` (planned, making, ready,
    failed), the `text` once written and any `error`; an ad its `title` and `text`."""
    return await request.app.state.fm.rundown(await who(request, admin=True), station_id)



# ---------------------------------------------------------------------- a station's own ads

def station_data(request, station_id):
    return json.loads(request.app.state.fm._row(station_id)["data"])


@router.get("/v1/admin/fm/{station_id}/ads")
async def fm_station_ads(request: Request, station_id: str = FM_ID):
    """The station's own ads and news spots, each with its takes (newest first)."""
    await who(request, admin=True)
    station_data(request, station_id)
    return {"ads": request.app.state.breaks.ads(station_id)}


@router.post("/v1/admin/fm/{station_id}/ads", status_code=201)
async def fm_station_ad_create(request: Request, body: Ad, station_id: str = FM_ID):
    """A new ad for the station, written in its style; made in the background."""
    await who(request, admin=True)
    station = station_data(request, station_id)
    return request.app.state.breaks.create_ad(body.model_dump(), station_id, station)


@router.put("/v1/admin/fm/{station_id}/ads/{ad_id}")
async def fm_station_ad_update(request: Request, body: Ad, station_id: str = FM_ID,
                               ad_id: str = AD_ID):
    await who(request, admin=True)
    station = station_data(request, station_id)
    return request.app.state.breaks.update_ad(ad_id, body.model_dump(), station_id, station)


@router.delete("/v1/admin/fm/{station_id}/ads/{ad_id}", status_code=204)
async def fm_station_ad_delete(request: Request, station_id: str = FM_ID, ad_id: str = AD_ID):
    await who(request, admin=True)
    request.app.state.breaks.delete_ad(ad_id, station_id)


@router.post("/v1/admin/fm/{station_id}/ads/{ad_id}/make", status_code=202)
async def fm_station_ad_make(request: Request, station_id: str = FM_ID, ad_id: str = AD_ID):
    """A new take now (an ad from the web searches again)."""
    await who(request, admin=True)
    breaks = request.app.state.breaks
    breaks._ad(ad_id, station_id)
    breaks.make_ad(ad_id, station_data(request, station_id))
    return breaks.ad_out(breaks._ad(ad_id))


@router.post("/v1/admin/fm/{station_id}/ads/{ad_id}/audio")
async def fm_station_ad_upload(request: Request, station_id: str = FM_ID, ad_id: str = AD_ID):
    await who(request, admin=True)
    data = await request.body()
    if not data or len(data) > 50 * 1024 * 1024:
        raise HTTPException(422, "Send an audio file of up to 50 MB.")
    return await request.app.state.breaks.upload_ad(ad_id, data, station_id)


@router.get("/v1/admin/fm/{station_id}/ads/{ad_id}/audio")
async def fm_station_ad_audio(request: Request, station_id: str = FM_ID, ad_id: str = AD_ID,
                              take: int = Query(default=0, ge=0, le=40), old: bool = False):
    """A take of the ad (0: the newest); with `old`, one of its kept takes (0: the newest
    of those)."""
    await who(request, admin=True)
    return FileResponse(request.app.state.breaks.ad_audio(ad_id, station_id, take, old),
                        media_type="audio/mpeg")



# ---------------------------------------------------------------------- a station's music

class Talk(Input):
    """Words for someone to say on a station: `speaker` "" (its own hosts), "rj:<id>" (an
    RJ made in the dashboard) or "voice:<id>" (a voice)."""
    text: str = Field(min_length=1, max_length=2000)
    speaker: str = Field(default="", pattern=r"^((rj|voice):[0-9a-f]{32})?$")


TALK_ID = PathParam(pattern=r"^[0-9a-f]{32}$")


@router.get("/v1/admin/fm/{station_id}/talks")
async def fm_talks(request: Request, station_id: str = FM_ID):
    """What the studio has had said on this station, newest first (the last 30 are kept):
    each can be heard (`…/talks/{id}/audio`) and put on air again with the studio's `over`
    or `play` and `what` "talk", `ref` its id."""
    await who(request, admin=True)
    station_data(request, station_id)
    return {"talks": request.app.state.breaks.talks(station_id)}


@router.post("/v1/admin/fm/{station_id}/talks", status_code=201)
async def fm_talk_make(request: Request, body: Talk, station_id: str = FM_ID):
    """Have someone say something: spoken now, and kept among the station's talks."""
    await who(request, admin=True)
    return await request.app.state.fm.talk(station_id, body.text, body.speaker)


@router.get("/v1/admin/fm/{station_id}/talks/{talk_id}/audio")
async def fm_talk_audio(request: Request, station_id: str = FM_ID, talk_id: str = TALK_ID):
    await who(request, admin=True)
    return FileResponse(request.app.state.breaks.talk_file(station_id, talk_id),
                        media_type="audio/mpeg")


@router.delete("/v1/admin/fm/{station_id}/talks/{talk_id}", status_code=204)
async def fm_talk_delete(request: Request, station_id: str = FM_ID, talk_id: str = TALK_ID):
    await who(request, admin=True)
    request.app.state.breaks.delete_talk(station_id, talk_id)


@router.post("/v1/admin/fm/{station_id}/ads/{ad_id}/takes")
async def fm_station_ad_take(request: Request, body: TakeChoice, station_id: str = FM_ID,
                             ad_id: str = AD_ID):
    """Choose between an ad's takes: `use` puts a kept take back on air, `retire` keeps
    one that is on air instead, `delete` deletes a kept one. Returns the ad."""
    await who(request, admin=True)
    station_data(request, station_id)
    return request.app.state.breaks.ad_take(ad_id, station_id, body.action, body.made, body.old)


@router.post("/v1/admin/fm/{station_id}/music/jingles")
async def fm_jingle_take(request: Request, body: TakeChoice, station_id: str = FM_ID):
    """Choose between the station's jingles, as with an ad's takes (`name`: the file)."""
    await who(request, admin=True)
    station_data(request, station_id)
    return request.app.state.breaks.jingle_take(station_id, body.action, body.name)


class JingleBody(Input):
    """A jingle to make: `text` in `voice_id`'s voice (else the station's jingle voice) over
    the opening of a talk-over track (`music`: "" for the station's mood, a mood,
    "track:<mood>/<file>", or "none" for the voice alone)."""
    text: str = Field(min_length=2, max_length=300)
    voice_id: str = Field(default="", pattern=r"^[0-9a-f]{0,32}$")
    music: str = Field(default="", pattern=BED_CHOICE)


@router.post("/v1/admin/fm/{station_id}/music/jingle", status_code=201)
async def fm_jingle_make(request: Request, body: JingleBody, station_id: str = FM_ID):
    """Make one more jingle for the station; its others stay. Returns its music."""
    await who(request, admin=True)
    return await request.app.state.breaks.make_jingle(
        station_id, station_data(request, station_id), body.text.strip(), body.voice_id,
        body.music)


@router.post("/v1/admin/fm/{station_id}/music/jingle/upload", status_code=201)
async def fm_jingle_upload(request: Request, station_id: str = FM_ID,
                           text: str = Query(default="", max_length=300)):
    """A finished jingle: the audio file as the request body. `text`: what to call it."""
    await who(request, admin=True)
    station_data(request, station_id)
    data = await request.body()
    if not data or len(data) > 50 * 1024 * 1024:
        raise HTTPException(422, "Send an audio file of up to 50 MB.")
    return await request.app.state.breaks.upload_jingle(station_id, data, text.strip())


@router.get("/v1/admin/fm/{station_id}/music")
async def fm_music(request: Request, station_id: str = FM_ID):
    """The station's music: beds the hosts talk over, stings, and jingles (its name shouted
    over a sting), with `status` and `making`."""
    await who(request, admin=True)
    station_data(request, station_id)
    return request.app.state.breaks.music(station_id)


@router.post("/v1/admin/fm/{station_id}/music", status_code=202)
async def fm_music_make(request: Request, station_id: str = FM_ID):
    """Make (again) the station's music, in the background: a few minutes, mostly loading
    the music model."""
    await who(request, admin=True)
    return request.app.state.breaks.make_music(station_id, station_data(request, station_id))


@router.get("/v1/admin/fm/{station_id}/music/{name}")
async def fm_music_file(request: Request, station_id: str = FM_ID,
                        name: str = PathParam(pattern=r"^[a-z]+-[0-9a-f]{8}-\d+\.mp3$")):
    await who(request, admin=True)
    return FileResponse(request.app.state.breaks.music_file(station_id, name),
                        media_type="audio/mpeg")
