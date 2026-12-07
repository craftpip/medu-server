"""The dashboard, live: `WS /backend/v1/dashboard/socket`.

The page says which topics the view it shows needs:
`{"type": "subscribe", "topics": ["devices", "status", ...], "activity_days": 1}`.
The server answers each new topic at once with `{"type": topic, "data": ...}` (the same as
the topic's GET) and sends it again only when it changed; `{"type": "ping"}` keeps the socket
open. Every second a cheap signature is compared (database reads, nothing from Jellyfin);
a topic's payload is only built when its signature moved. Work shared by every open page
(the server status, AudioMuse's progress, the analysis chart) is done once for all of them.

Topics: `devices` (your devices, as GET /v1/devices, pushed by the device hub), and for
administrators only `status` (GET /v1/admin/status), `activity` (GET /v1/admin/activity),
`failures` (GET /v1/admin/acoustic/failures), `stations` (`{"settings": GET /v1/admin/fm,
"live": GET /v1/fm}`) and `beds` (GET /v1/admin/fm/beds)."""

import asyncio
import json
import logging
import time
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException, WebSocketDisconnect

from . import activity as activity_log
from .audiomuse import ProviderUnavailable
from .devices import Devices, Listener, positions

logger = logging.getLogger(__name__)

ADMIN_TOPICS = {"status", "activity", "failures", "stations", "beds", "requests"}
TOPICS = ADMIN_TOPICS | {"devices"}


def schedule(state):
    """When the catalogue syncs by itself, and what follows each sync."""
    hours = state.settings.sync_interval_hours
    due = state.catalogue.seconds_until_due(hours * 3600) if hours else None
    last_auto = state.catalogue.meta("audiomuse_auto_last")
    return {"sync_interval_hours": hours or None,
            "next_sync_seconds": max(0, due) if due is not None else None,
            # The same moment as a time (ms), which doesn't move from second to second.
            "next_sync_at": int(time.time() + max(0, due)) * 1000 if due is not None else None,
            "acoustic_after_sync": bool(state.settings.acoustic_auto_analysis),
            "audiomuse_after_sync": state.catalogue.meta("audiomuse_after_sync") == "1",
            "audiomuse_auto_last": json.loads(last_auto) if last_auto else None}


async def audiomuse_status(state):
    """AudioMuse's side of the status page (its models, its task, the coverage)."""
    provider = {"configured": state.audiomuse.configured, "reachable": False}
    if state.audiomuse.configured:
        try:
            provider["models"] = await state.audiomuse.status()
            provider["reachable"] = True
            provider["task"] = await state.audiomuse.task(state.catalogue.status()["tracks"])
            provider["history"] = state.catalogue.record_audiomuse(provider["task"])
            # Exact coverage from per-track checks; AudioMuse's own totals don't match the library.
            provider["coverage"] = activity_log.audiomuse_coverage(state.catalogue)
            if provider["task"]:
                activity_log.record_audiomuse_count(state.catalogue,
                                                    provider["task"].get("songs_analyzed"))
        except ProviderUnavailable:
            provider["error"] = "AudioMuse is unavailable, unauthorized or not initialized"
    return provider


def status_payload(state, provider):
    """GET /v1/admin/status, with AudioMuse's part already read."""
    return {"catalogue": state.catalogue.status(), "acoustic": state.acoustic.status(),
            "audiomuse": provider, "indexing_configured": state.settings.indexing_configured,
            "path_mapping_count": len(state.acoustic.path_map),
            "music_libraries": state.acoustic.libraries(),
            "schedule": schedule(state)}


def activity_payload(state, days):
    """GET /v1/admin/activity: analysis progress per 15 minutes and what runs right now."""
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


def dumps(value):
    return json.dumps(value, sort_keys=True, default=str)


class Feed(Listener):
    """One dashboard page: the device hub delivers its devices like any other listener's."""

    async def deliver(self, snapshot, signed, now):
        body = Devices.arrange(snapshot, self.current)
        if await self.send({"type": "devices", "data": body}):
            self.signature, self.positions, self.sent_at = signed, positions(snapshot), now


class Dashboard:
    tick = 1.0              # how often signatures are compared
    ping_interval = 25.0
    remote_busy, remote_idle = 5.0, 30.0     # AudioMuse and Jellyfin, while busy / idle
    activity_busy, activity_idle = 15.0, 60.0

    def __init__(self, state, version=""):
        self.state, self.version = state, version
        self.memo = {}
        self.locks = {}

    def forget(self):
        """Read everything afresh at the next tick (something was just started)."""
        self.memo.clear()

    async def shared(self, name, ttl, compute):
        """`compute()`'s value, worked out at most once per `ttl` seconds for every page."""
        async with self.locks.setdefault(name, asyncio.Lock()):
            hit = self.memo.get(name)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
            value = await compute()
            self.memo[name] = (time.monotonic(), value)
            return value

    # ------------------------------------------------------------------ server status

    async def remote(self, busy):
        """AudioMuse's progress and whether Jellyfin answers: every few seconds while
        something runs, every half minute otherwise."""
        async def read():
            state = self.state
            provider = await audiomuse_status(state)
            try:
                response = await state.gateway.get(
                    state.settings.jellyfin_url + "/System/Info/Public", timeout=5)
                response.raise_for_status()
                ready = True
            except httpx.HTTPError:
                ready = False
            return {"provider": provider, "jellyfin_ready": ready}
        return await self.shared("remote", self.remote_busy if busy else self.remote_idle, read)

    def busy(self):
        """Whether a sync, a local analysis or an AudioMuse run is going (from the last
        reads: nothing is asked for this)."""
        hit = self.memo.get("status")
        if not hit:
            return False
        status = hit[1][0]
        task = status["audiomuse"].get("task") or {}
        return ((status["catalogue"].get("last_run") or {}).get("state") == "running"
                or (status["acoustic"].get("last_run") or {}).get("state") == "running"
                or str(task.get("status") or "").upper() in activity_log.ACTIVE)

    async def status(self):
        """(payload, its JSON): local reads every second, AudioMuse's part as `remote`."""
        async def read():
            remote = await self.remote(self.busy())
            payload = status_payload(self.state, remote["provider"])
            payload["schedule"].pop("next_sync_seconds")  # a clock; next_sync_at stays put
            payload["jellyfin_ready"] = remote["jellyfin_ready"]
            payload["version"] = self.version
            return payload, dumps(payload)
        return await self.shared("status", self.tick * 0.9, read)

    async def activity(self, days):
        async def read():
            payload = await asyncio.to_thread(activity_payload, self.state, days)
            return payload, dumps(payload)
        ttl = self.activity_busy if self.busy() else self.activity_idle
        return await self.shared(f"activity:{days}", ttl, read)

    # ------------------------------------------------------------------ signatures

    async def signature(self, topic):
        async def read():
            state = self.state
            if topic == "failures":
                with state.catalogue.db() as db:
                    return tuple(db.execute(
                        "SELECT COUNT(*), MAX(last_failed), SUM(attempts), COUNT(deleted) "
                        "FROM acoustic_failures").fetchone())
            if topic == "beds":
                library = state.breaks.bed_library()
                root = state.beds.root
                moods = sorted(d.name for d in root.iterdir() if d.is_dir()) \
                    if root.is_dir() else []
                return dumps([state.beds.job, moods,
                              {m: [f.name for f in fs] for m, fs in library.items()}])
            if topic == "stations":
                return self.stations_signature()
            if topic == "requests":
                return state.ai.noted
            raise KeyError(topic)
        return await self.shared(f"sig:{topic}", self.tick * 0.9, read)

    def stations_signature(self):
        """Every station's settings, and the entry each has on air now (read, not planned:
        planning further ahead is left to the payload)."""
        now = self.state.fm.clock()
        with self.state.catalogue.db() as db:
            rows = [tuple(r) for r in db.execute("SELECT * FROM fm_stations ORDER BY id")]
            on_air = [tuple(r) for r in db.execute(
                "SELECT station_id, start, item_id FROM fm_log WHERE start<=? AND start+seconds>? "
                "ORDER BY station_id", (now, now))]
        return hash((tuple(rows), tuple(on_air)))

    async def payload(self, topic, identity, days):
        state = self.state
        if topic == "status":
            return (await self.status())[0]
        if topic == "activity":
            return (await self.activity(days))[0]
        if topic == "failures":
            return {"failures": state.acoustic.failures()}
        if topic == "beds":
            return await state.beds.listing()
        if topic == "requests":
            return state.ai.requests()
        if topic == "stations":
            return {"settings": state.fm.admin_list(identity),
                    "live": await state.fm.listing(identity)}
        raise KeyError(topic)

    async def changed(self, topic, identity, days, seen):
        """The topic's payload if it differs from what this page has (`seen` is updated)."""
        if topic == "status":
            payload, text = await self.status()
        elif topic == "activity":
            payload, text = await self.activity(days)
        else:
            mark = await self.signature(topic)
            if seen.get(("sig", topic)) == mark:
                return None
            payload = await self.payload(topic, identity, days)
            text = dumps(payload)
            if topic == "stations":
                # Reading what's on air plans the stations further ahead; that is not news.
                self.memo.pop("sig:stations", None)
                mark = await self.signature(topic)
            seen[("sig", topic)] = mark
        if seen.get(topic) == text:
            return None
        seen[topic] = text
        return payload

    # ------------------------------------------------------------------ one page

    async def serve(self, websocket, identity):
        """Run one accepted socket until it disconnects."""
        hub = self.state.devices.hub
        feed = Feed(websocket, identity, None)
        inbox = asyncio.Queue()
        topics, seen, days = set(), {}, 1
        joined = None

        async def read():
            try:
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    try:
                        incoming = json.loads(message.get("text") or "null")
                    except ValueError:
                        continue
                    if isinstance(incoming, dict):
                        await inbox.put(incoming)
            except (WebSocketDisconnect, RuntimeError):
                pass
            finally:
                await inbox.put(None)

        reader = asyncio.create_task(read())
        pinged = time.monotonic()
        try:
            while not feed.closed:
                try:
                    incoming = await asyncio.wait_for(inbox.get(), self.tick)
                except asyncio.TimeoutError:
                    incoming = {}
                if incoming is None:
                    break
                if incoming.get("type") == "subscribe":
                    asked = incoming.get("topics")
                    asked = {t for t in asked if t in TOPICS} if isinstance(asked, list) else set()
                    refused = asked & ADMIN_TOPICS if not identity.admin else set()
                    if refused:
                        await feed.send({"type": "error", "topics": sorted(refused),
                                         "detail": "Jellyfin administrator required"})
                    asked -= refused
                    wanted_days = incoming.get("activity_days", days)
                    if isinstance(wanted_days, int) and 1 <= wanted_days <= 31 \
                            and wanted_days != days:
                        days = wanted_days
                        seen.pop("activity", None)
                    for topic in topics - asked:  # asked again later, it is sent afresh
                        seen.pop(topic, None)
                        seen.pop(("sig", topic), None)
                    topics = asked
                    if "devices" in topics and not joined:
                        joined = hub.join(feed)
                    elif "devices" not in topics and joined:
                        await hub.leave(*joined, feed)
                        feed.signature = None
                        joined = None
                elif incoming.get("type") == "ping":
                    await feed.send({"type": "pong"})
                for topic in sorted(topics - {"devices"}):
                    try:
                        data = await self.changed(topic, identity, days, seen)
                    except HTTPException:
                        continue
                    except Exception:  # a page is never cut off by one topic failing
                        logger.warning("Dashboard topic %s could not be read", topic,
                                       exc_info=True)
                        continue
                    if data is not None:
                        await feed.send({"type": topic, "data": data})
                if time.monotonic() - pinged > self.ping_interval:
                    pinged = time.monotonic()
                    await feed.send({"type": "ping"})
        finally:
            feed.closed = True
            reader.cancel()
            if joined:
                await hub.leave(*joined, feed)
