import asyncio
import json
import logging
import sqlite3
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx

from . import libraries
from .config import Settings

logger = logging.getLogger(__name__)

def now():
    return datetime.now(timezone.utc).isoformat()


class Progress:
    """Server-side ETA from the recent rate (a sliding window of samples).

    A window rather than the whole run keeps a burst of quickly skipped work at the
    start of a run from making the estimate wildly optimistic.
    """

    def __init__(self, window=300):
        self.window, self.samples = window, deque()

    def record(self, done):
        now = time.monotonic()
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[0][0] > self.window:
            self.samples.popleft()

    def rate(self):
        """Items per second over the window, or None while there isn't enough data."""
        if len(self.samples) < 2:
            return None
        (t0, d0), (t1, d1) = self.samples[0], self.samples[-1]
        if t1 - t0 < 20 or d1 <= d0:
            return None
        return (d1 - d0) / (t1 - t0)

    def eta(self, total, remaining=None):
        """Seconds remaining, or None while there isn't enough data to estimate."""
        rate = self.rate()
        if rate is None:
            return None
        if remaining is None:
            remaining = total - self.samples[-1][1]
        return max(0.0, remaining / rate)


class Catalogue:
    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client
        self.task = None
        self.on_complete = None
        # Called with the finished run (a dict with "added" and "removed") after each good sync.
        self.after_sync = []
        self.progress, self.total = None, None
        # Jellyfin's own song count at the last quick check: (count, when), or None.
        self.upstream = None
        settings.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            # WAL lets the analysis thread read while the event loop writes.
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tracks (
                    item_id TEXT PRIMARY KEY, metadata TEXT NOT NULL, seen_run INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY, state TEXT NOT NULL, started TEXT NOT NULL,
                    finished TEXT, count INTEGER NOT NULL DEFAULT 0, error TEXT
                );
                CREATE TABLE IF NOT EXISTS staged_tracks (
                    run_id INTEGER, item_id TEXT, metadata TEXT,
                    PRIMARY KEY(run_id, item_id)
                );
                CREATE TABLE IF NOT EXISTS backend_meta (name TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS audiomuse_tasks (
                    task_id TEXT PRIMARY KEY, task_type TEXT, status TEXT, message TEXT,
                    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, started TEXT,
                    finished TEXT, running_seconds REAL, failed_albums INTEGER
                );
            """)
            run_columns = {r["name"] for r in db.execute("PRAGMA table_info(runs)")}
            for column in ("added", "removed"):
                if column not in run_columns:
                    db.execute(f"ALTER TABLE runs ADD COLUMN {column} INTEGER")
            # Song counts around each AudioMuse run (AudioMuse itself only reports albums).
            task_columns = {r["name"] for r in db.execute("PRAGMA table_info(audiomuse_tasks)")}
            for column in ("songs_first", "songs_last", "library_first", "library_last"):
                if column not in task_columns:
                    db.execute(f"ALTER TABLE audiomuse_tasks ADD COLUMN {column} INTEGER")
            source = db.execute(
                "SELECT value FROM backend_meta WHERE name='jellyfin_url'"
            ).fetchone()
            if source and source[0] != settings.jellyfin_url:
                raise ValueError("Use a separate DATABASE_PATH when changing Jellyfin servers")
            db.execute("INSERT OR IGNORE INTO backend_meta VALUES ('jellyfin_url', ?)",
                       (settings.jellyfin_url,))
            db.execute("DELETE FROM staged_tracks")
            sanitized = db.execute(
                "SELECT 1 FROM backend_meta WHERE name='metadata_sanitized_v1'"
            ).fetchone()
            if not sanitized:
                for row in db.execute("SELECT item_id, metadata FROM tracks").fetchall():
                    metadata = json.loads(row["metadata"])
                    if "MediaSources" in metadata:
                        metadata.pop("MediaSources")
                        db.execute("UPDATE tracks SET metadata=? WHERE item_id=?",
                                   (json.dumps(metadata), row["item_id"]))
                db.execute("INSERT INTO backend_meta VALUES ('metadata_sanitized_v1', '1')")
            db.execute(
                "UPDATE runs SET state='interrupted', finished=? WHERE state='running'", (now(),)
            )

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.settings.database_path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def auth(token=None):
        # The current Jellyfin scheme; newer servers can reject X-Emby-Token.
        value = ('MediaBrowser Client="MEDU Server", Device="Indexer", '
                 'DeviceId="medu-indexer", Version="0.2.0"')
        return {"Authorization": value + (f', Token="{token}"' if token else "")}

    def seconds_until_due(self, interval):
        """Seconds until the next scheduled sync, counted from the last run's start."""
        with self.db() as db:
            last = db.execute("SELECT started FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        if not last:
            return interval
        try:
            started = datetime.fromisoformat(last[0])
        except ValueError:
            return 0
        return interval - (datetime.now(timezone.utc) - started).total_seconds()

    def status(self):
        with self.db() as db:
            recent = [dict(r) for r in db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 10")]
            count = db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        last = dict(recent[0]) if recent else None
        if last and last["state"] == "running":
            last["total"] = self.total
            last["eta_seconds"] = (
                self.progress.eta(self.total) if self.progress and self.total else None
            )
        upstream = {"tracks": self.upstream[0], "checked": self.upstream[1]} if self.upstream else None
        return {"tracks": count, "last_run": last, "recent": recent, "upstream": upstream}

    async def upstream_count(self):
        """How many songs Jellyfin has right now (one tiny request), or None if it can't say.
        Lets the scheduler sync as soon as songs are added instead of waiting hours."""
        token, count = None, None
        try:
            response = await self.client.post(
                self.settings.jellyfin_url + "/Users/AuthenticateByName", headers=self.auth(),
                json={"Username": self.settings.jellyfin_username,
                      "Pw": self.settings.jellyfin_password}, timeout=30)
            response.raise_for_status()
            auth = response.json()
            token = auth["AccessToken"]
            response = await self.client.get(
                self.settings.jellyfin_url + f"/Users/{auth['User']['Id']}/Items",
                headers=self.auth(token),
                params={"Recursive": "true", "IncludeItemTypes": "Audio", "Limit": 0},
                timeout=60)
            response.raise_for_status()
            value = response.json()["TotalRecordCount"]
            count = value if isinstance(value, int) and not isinstance(value, bool) else None
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            count = None
        finally:
            if token:
                try:
                    await self.client.post(self.settings.jellyfin_url + "/Sessions/Logout",
                                           headers=self.auth(token), timeout=10)
                except httpx.HTTPError:
                    pass
        if count is not None:
            self.upstream = (count, now())
        return count

    ACTIVE = {"RUNNING", "STARTED", "PROGRESS", "PENDING", "QUEUED"}

    def library_roots(self):
        """Folders of Jellyfin's music libraries, as of the last sync ([] if never listed)."""
        try:
            roots = json.loads(self.meta("music_library_roots", "[]"))
        except ValueError:
            return []
        return [r for r in roots if isinstance(r, str)] if isinstance(roots, list) else []

    def meta(self, name, default=None):
        with self.db() as db:
            row = db.execute("SELECT value FROM backend_meta WHERE name=?", (name,)).fetchone()
        return row[0] if row else default

    def set_meta(self, name, value):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO backend_meta VALUES (?, ?)", (name, value))

    def record_audiomuse(self, task):
        """Remember each AudioMuse task this server sees, newest first (AudioMuse only reports
        its latest task, without times). When a task is first seen already finished, its finish
        time is unknown: it ended before `first_seen`."""
        now = datetime.now(timezone.utc)
        with self.db() as db:
            if task and task.get("task_id"):
                active = str(task.get("status") or "").upper() in self.ACTIVE
                running = task.get("running_seconds")
                started = ((now - timedelta(seconds=running)).isoformat()
                           if active and isinstance(running, (int, float)) else None)
                row = db.execute("SELECT status, finished FROM audiomuse_tasks WHERE task_id=?",
                                 (task["task_id"],)).fetchone()
                songs, library = task.get("songs_analyzed"), task.get("library_tracks")
                if row is None:
                    # Counts are only a true "before" when the run is first seen still running.
                    first = (songs, library) if active else (None, None)
                    db.execute(
                        """INSERT INTO audiomuse_tasks(task_id, task_type, status, message,
                           first_seen, last_seen, started, finished, running_seconds,
                           failed_albums, songs_first, songs_last, library_first, library_last)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (task["task_id"], task.get("task_type"), task.get("status"),
                         task.get("message"), now.isoformat(), now.isoformat(), started, None,
                         running, task.get("failed_albums"), first[0],
                         songs if active else None, first[1], library if active else None))
                else:
                    was_active = str(row["status"] or "").upper() in self.ACTIVE
                    ended = now.isoformat() if was_active and not active else None
                    finished = row["finished"] or ended
                    db.execute(
                        """UPDATE audiomuse_tasks SET status=?, message=?, last_seen=?, finished=?,
                           running_seconds=?, failed_albums=?, started=COALESCE(started, ?),
                           songs_last=CASE WHEN ? THEN COALESCE(?, songs_last) ELSE songs_last END,
                           library_last=CASE WHEN ? THEN COALESCE(?, library_last)
                                             ELSE library_last END
                           WHERE task_id=?""",
                        (task.get("status"), task.get("message"), now.isoformat(), finished,
                         running,
                         task.get("failed_albums"), started,
                         # Keep updating until the first poll after it ends, then freeze.
                         bool(was_active), songs, bool(was_active), library, task["task_id"]))
            return [dict(r) for r in db.execute(
                "SELECT * FROM audiomuse_tasks ORDER BY first_seen DESC LIMIT 10")]

    def start(self):
        if self.task and not self.task.done():
            return None
        with self.db() as db:
            cursor = db.execute(
                "INSERT INTO runs(state, started) VALUES ('running', ?)", (now(),)
            )
            run_id = cursor.lastrowid
        self.task = asyncio.create_task(self.sync(run_id))
        return run_id

    async def sync(self, run_id):
        token = None
        count = 0
        total = None
        self.progress, self.total = Progress(), None
        try:
            # This client is separate from the gateway client: cookies and tokens cannot leak.
            response = await self.client.post(
                self.settings.jellyfin_url + "/Users/AuthenticateByName",
                headers=self.auth(),
                json={"Username": self.settings.jellyfin_username,
                      "Pw": self.settings.jellyfin_password},
                timeout=30,
            )
            response.raise_for_status()
            auth = response.json()
            token, user_id = auth["AccessToken"], auth["User"]["Id"]
            while True:
                response = await self.client.get(
                    self.settings.jellyfin_url + f"/Users/{user_id}/Items",
                    headers=self.auth(token),
                    params={"Recursive": "true", "IncludeItemTypes": "Audio",
                            # MediaSources is large and never stored; don't fetch it.
                            "Fields": "Path,ProviderIds,Genres,DateCreated",
                            "StartIndex": count, "Limit": self.settings.catalogue_page_size,
                            "SortBy": "SortName", "SortOrder": "Ascending"},
                    timeout=60,
                )
                response.raise_for_status()
                page = response.json()
                items = page["Items"]
                if total is None:
                    total = self.total = page["TotalRecordCount"]
                elif total != page["TotalRecordCount"]:
                    raise ValueError("Catalogue changed during synchronization")
                with self.db() as db:
                    for item in items:
                        # Do not retain service-account user data or stream credentials.
                        metadata = {key: item[key] for key in (
                            "Id", "Name", "Album", "Artists", "AlbumArtist", "RunTimeTicks",
                            "Path", "ProviderIds", "Genres", "DateCreated",
                        ) if key in item}
                        db.execute(
                            "INSERT OR REPLACE INTO staged_tracks VALUES (?, ?, ?)",
                            (run_id, item["Id"], json.dumps(metadata)),
                        )
                    count += len(items)
                    self.progress.record(count)
                    db.execute("UPDATE runs SET count=? WHERE id=?", (count, run_id))
                if not items and count < total:
                    raise ValueError("Incomplete upstream catalogue")
                if count >= total:
                    break
            with self.db() as db:
                unique = db.execute("SELECT COUNT(*) FROM staged_tracks WHERE run_id=?",
                                    (run_id,)).fetchone()[0]
                if unique != total:
                    raise ValueError("Catalogue changed during pagination")
                added = db.execute(
                    "SELECT COUNT(*) FROM staged_tracks s WHERE run_id=? AND NOT EXISTS "
                    "(SELECT 1 FROM tracks t WHERE t.item_id = s.item_id)", (run_id,)).fetchone()[0]
                removed = db.execute(
                    "SELECT COUNT(*) FROM tracks t WHERE NOT EXISTS (SELECT 1 FROM staged_tracks s "
                    "WHERE s.run_id=? AND s.item_id = t.item_id)", (run_id,)).fetchone()[0]
                db.execute("UPDATE runs SET added=?, removed=? WHERE id=?",
                           (added, removed, run_id))
                db.execute(
                    "INSERT OR REPLACE INTO tracks SELECT item_id,metadata,run_id "
                    "FROM staged_tracks WHERE run_id=?", (run_id,)
                )
                db.execute("DELETE FROM tracks WHERE seen_run != ?", (run_id,))
                db.execute("DELETE FROM staged_tracks WHERE run_id=?", (run_id,))
                db.execute(
                    "UPDATE runs SET state='completed', finished=? WHERE id=?", (now(), run_id)
                )
            self.upstream = (total, now())  # Jellyfin had exactly this many when it finished
            await libraries.record(self, token, user_id)
        except asyncio.CancelledError:
            self.finish_failed(run_id, "interrupted", "Service stopped during synchronization")
            raise
        except Exception:
            # Never persist HTTP exception text: URLs/bodies can contain credentials.
            self.finish_failed(
                run_id, "failed", "Catalogue sync failed; check Jellyfin configuration"
            )
        finally:
            with self.db() as db:
                db.execute("DELETE FROM staged_tracks WHERE run_id=?", (run_id,))
            if token:
                try:
                    await self.client.post(
                        self.settings.jellyfin_url + "/Sessions/Logout",
                        headers=self.auth(token), timeout=10,
                    )
                except httpx.HTTPError:
                    pass
        with self.db() as db:
            finished = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if finished and finished["state"] == "completed":
            for hook in self.after_sync:
                try:
                    result = hook(dict(finished))
                    if asyncio.iscoroutine(result):
                        asyncio.get_running_loop().create_task(result)
                except Exception:
                    logger.warning("A follow-up to the catalogue sync could not start")
        if self.on_complete:
            state = finished
            if state and state["state"] == "completed":
                try:
                    self.on_complete()
                except Exception:
                    # Sync is already committed; a follow-up analysis can be started manually.
                    logger.warning("Could not start automatic acoustic analysis")

    def finish_failed(self, run_id, state, error):
        with self.db() as db:
            db.execute(
                "UPDATE runs SET state=?, finished=?, error=? WHERE id=?",
                (state, now(), error, run_id),
            )

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            return True
        return False
