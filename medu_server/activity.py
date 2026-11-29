"""Analysis progress for the status page: songs added, analysed and failed per 15 minutes,
and what runs right now.

- Added: Jellyfin's own date added for each song in the catalogue.
- Local analysis: every analysed file is counted in `work_log` by the hour it finished. Hours
  before that log existed are estimated by spreading each run's total evenly over its run time
  (flagged by `local_estimated_until`).
- AudioMuse doesn't date its work, so the server samples its total every few minutes
  (`audiomuse_samples`); an hour's figure is how much the total grew. Hours before the first
  sample are None, never a made-up zero.
"""
import asyncio
import bisect
import json
from datetime import datetime, timedelta, timezone

SAMPLE_SECONDS = 5 * 60
ACTIVE = {"RUNNING", "STARTED", "PROGRESS", "PENDING", "QUEUED"}


def ensure_tables(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS work_log (
            hour TEXT, kind TEXT, count INTEGER NOT NULL, PRIMARY KEY(hour, kind)
        );
        CREATE TABLE IF NOT EXISTS audiomuse_samples (at REAL PRIMARY KEY, count INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS audiomuse_known (
            item_id TEXT PRIMARY KEY, known INTEGER NOT NULL, checked REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pending_samples (
            at REAL PRIMARY KEY, tracks INTEGER NOT NULL, local_done INTEGER, audiomuse_done INTEGER
        );
    """)


BUCKET_MINUTES = 15


def floor_bucket(moment):
    m = moment.astimezone(timezone.utc)
    return m.replace(minute=m.minute - m.minute % BUCKET_MINUTES, second=0, microsecond=0)


def hour_key(moment):
    """The 15-minute bucket a moment falls in (UTC), e.g. 2026-11-24T11:45."""
    return floor_bucket(moment).strftime("%Y-%m-%dT%H:%M")


def count_work(catalogue, kind, amount=1, now=None):
    """Count finished work (e.g. one locally analysed song) in the current 15-minute bucket."""
    now = now or datetime.now(timezone.utc)
    with catalogue.db() as db:
        ensure_tables(db)
        db.execute("INSERT INTO work_log VALUES (?, ?, ?) ON CONFLICT(hour, kind) "
                   "DO UPDATE SET count = count + excluded.count", (hour_key(now), kind, amount))


def record_audiomuse_count(catalogue, count, now=None):
    """Remember AudioMuse's total number of analysed songs at this moment."""
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return
    now = now or datetime.now(timezone.utc)
    with catalogue.db() as db:
        ensure_tables(db)
        db.execute("INSERT OR REPLACE INTO audiomuse_samples VALUES (?, ?)",
                   (now.timestamp(), count))
        db.execute("DELETE FROM audiomuse_samples WHERE at < ?", (now.timestamp() - 40 * 86400,))


async def check_audiomuse(catalogue, audiomuse, budget=3000, recheck=300, concurrency=6):
    """Ask AudioMuse, track by track, which library tracks it has analysed.

    AudioMuse's own totals don't match the library (it counts a song kept in several folders
    once, and keeps tracks that are gone), so this is the only exact count. New and not-yet-
    analysed tracks are checked first; known ones are re-checked a few at a time."""
    now = datetime.now(timezone.utc).timestamp()
    with catalogue.db() as db:
        ensure_tables(db)
        db.execute("DELETE FROM audiomuse_known WHERE item_id NOT IN (SELECT item_id FROM tracks)")
        todo = [r[0] for r in db.execute(
            "SELECT t.item_id FROM tracks t LEFT JOIN audiomuse_known k ON k.item_id = t.item_id "
            "WHERE k.item_id IS NULL OR k.known = 0 ORDER BY k.checked IS NOT NULL, k.checked "
            "LIMIT ?", (budget,))]
        todo += [r[0] for r in db.execute(
            "SELECT item_id FROM audiomuse_known WHERE known = 1 ORDER BY checked LIMIT ?",
            (recheck,))]
    gate = asyncio.Semaphore(concurrency)

    async def one(item_id):
        async with gate:
            return item_id, await audiomuse.knows(item_id)

    results = await asyncio.gather(*(one(i) for i in todo))
    with catalogue.db() as db:
        for item_id, known in results:
            if known is not None:  # no answer: leave it for the next round
                db.execute("INSERT OR REPLACE INTO audiomuse_known VALUES (?, ?, ?)",
                           (item_id, int(known), now))
    return sum(1 for _, k in results if k is not None)


def missing_ids(catalogue):
    """Library tracks the last per-song check found AudioMuse hasn't analysed, sorted."""
    with catalogue.db() as db:
        ensure_tables(db)
        return [r[0] for r in db.execute(
            "SELECT k.item_id FROM audiomuse_known k JOIN tracks t ON t.item_id = k.item_id "
            "WHERE k.known = 0 ORDER BY k.item_id")]


def audiomuse_coverage(catalogue, missing_limit=50):
    """Exact AudioMuse coverage of the library, from the per-track checks.

    `complete` is False until every track has been checked at least once; until then the
    counts are partial and must not be shown as the library's state."""
    with catalogue.db() as db:
        ensure_tables(db)
        tracks = db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        checked, known = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(k.known), 0) FROM audiomuse_known k "
            "JOIN tracks t ON t.item_id = k.item_id").fetchone()
        missing = []
        for row in db.execute(
                "SELECT t.metadata FROM audiomuse_known k JOIN tracks t ON t.item_id = k.item_id "
                "WHERE k.known = 0 LIMIT ?", (missing_limit,)):
            meta = json.loads(row[0])
            parts = str(meta.get("Path") or "").split("/")
            missing.append({"name": str(meta.get("Name") or parts[-1])[:300],
                            "folder": parts[-2][:300] if len(parts) > 1 else "",
                            "added": meta.get("DateCreated")})
    return {"tracks": tracks, "checked": checked, "known": known,
            "missing_count": checked - known, "missing": missing,
            "complete": tracks > 0 and checked >= tracks}


def pending_counts(tracks, local_done, audiomuse_done):
    """Songs still waiting at each step, and overall (waiting for at least one step)."""
    def left(done):
        return max(0, tracks - done) if isinstance(done, int) and isinstance(tracks, int) else None
    local, muse = left(local_done), left(audiomuse_done)
    known = [v for v in (local, muse) if v is not None]
    return {"local": local, "audiomuse": muse, "total": max(known) if known else None}


# AudioMuse's per-song lookup (similar tracks) only finds a song once the run that analysed it
# has finished, so during a run the exact per-track count stands still and then jumps by
# thousands. Until it catches up, count the run's own progress (its analysed total's growth).
RUN_HOLD_SECONDS = 30 * 60  # after a run ends, until the per-track check has caught up


class RunCredit:
    """AudioMuse's done count at a moment, with the current run's progress credited."""

    def __init__(self, db, now):
        self.windows = []
        for started, finished in db.execute(
                "SELECT started, finished FROM audiomuse_tasks WHERE started IS NOT NULL"):
            begin, end = parse_time(started), parse_time(finished) or now
            if begin and end >= begin:
                self.windows.append((begin.timestamp(), end.timestamp()))
        self.windows.sort()
        start = self.windows[0][0] - 3600 if self.windows else now.timestamp()
        self.songs = [tuple(r) for r in db.execute(
            "SELECT at, count FROM audiomuse_samples WHERE at >= ? ORDER BY at", (start,))]
        self.known = [tuple(r) for r in db.execute(
            "SELECT at, audiomuse_done FROM pending_samples "
            "WHERE at >= ? AND audiomuse_done IS NOT NULL ORDER BY at", (start,))]

    @staticmethod
    def last(series, at):
        """The last value at or before `at` (series sorted by time), or None."""
        i = bisect.bisect_right(series, (at, float("inf")))
        return series[i - 1][1] if i else None

    def __call__(self, at, done, tracks):
        if not isinstance(done, int) or not isinstance(tracks, int):
            return done
        for begin, end in self.windows:
            if not begin <= at <= end + RUN_HOLD_SECONDS:
                continue
            base_songs, songs = self.last(self.songs, begin), self.last(self.songs, min(at, end))
            base_known = self.last(self.known, begin)
            if None in (base_songs, songs, base_known):
                continue
            # AudioMuse counts a song kept in several folders once; the library counts each
            # copy. Scale its progress by copies per song at the run's start.
            copies = min(2.0, max(1.0, base_known / base_songs)) if base_songs else 1.0
            done = max(done, min(tracks, base_known + round(max(0, songs - base_songs) * copies)))
        return done


def latest_audiomuse_done(db):
    """The last exact AudioMuse count sampled, for moments the per-track check is catching up."""
    row = db.execute("SELECT audiomuse_done FROM pending_samples WHERE audiomuse_done IS NOT NULL "
                     "ORDER BY at DESC LIMIT 1").fetchone()
    return row[0] if row else None


def record_pending(catalogue, tracks, local_done, audiomuse_done, now=None):
    """Remember how many songs the library has and how many each analysis step has done."""
    if not isinstance(tracks, int):
        return
    now = now or datetime.now(timezone.utc)
    with catalogue.db() as db:
        ensure_tables(db)
        db.execute("INSERT OR REPLACE INTO pending_samples VALUES (?, ?, ?, ?)",
                   (now.timestamp(), tracks, local_done, audiomuse_done))
        db.execute("DELETE FROM pending_samples WHERE at < ?", (now.timestamp() - 40 * 86400,))


def parse_time(value):
    """An ISO timestamp (Jellyfin's seven fractional digits included) as an aware datetime."""
    if not isinstance(value, str) or len(value) < 19:
        return None
    tail, zone = value[19:], timezone.utc
    for sign in ("+", "-"):
        if sign in tail:
            try:
                zone = datetime.strptime(tail[tail.index(sign):].replace(":", ""), "%z").tzinfo
            except ValueError:
                return None
            break
    try:
        return datetime.fromisoformat(value[:19]).replace(tzinfo=zone)
    except ValueError:
        return None


def progress(catalogue, days=7, now=None, running=None):
    """Counts per 15 minutes, oldest first, ending with the current bucket; plus speeds now.

    `running` says which jobs run at this moment: {"sync", "local", "audiomuse"} -> bool,
    and may carry a live local rate ("local_rate", songs per hour)."""
    now = now or datetime.now(timezone.utc)
    step = timedelta(minutes=BUCKET_MINUTES)
    count = days * 24 * 60 // BUCKET_MINUTES
    current = floor_bucket(now)
    first = current - step * (count - 1)
    keys = [hour_key(first + step * i) for i in range(count)]
    rows = {k: {"at": k + ":00Z", "added": 0, "local": 0, "audiomuse": None, "failed": 0,
                "pending": None, "pending_local": None, "pending_audiomuse": None,
                "failed_local": 0, "failed_audiomuse": 0, "failed_sync": 0} for k in keys}

    with catalogue.db() as db:
        ensure_tables(db)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        local_runs = "acoustic_runs" in tables  # created by the local-analysis module
        for (created,) in db.execute("SELECT json_extract(metadata, '$.DateCreated') FROM tracks"):
            moment = parse_time(created)
            if moment and hour_key(moment) in rows:
                rows[hour_key(moment)]["added"] += 1
        logged = {r["hour"]: r["count"] for r in db.execute(
            "SELECT hour, count FROM work_log WHERE kind='local'")}
        logged_failed = {r["hour"]: r["count"] for r in db.execute(
            "SELECT hour, count FROM work_log WHERE kind='local_failed'")}
        failed_runs = [dict(r) for r in db.execute(
            "SELECT started, finished, failed FROM acoustic_runs WHERE failed > 0")
        ] if local_runs else []
        sync_failures = [r[0] for r in db.execute(
            "SELECT started FROM runs WHERE state='failed'")]
        muse_failures = [dict(r) for r in db.execute(
            "SELECT status, failed_albums, finished, last_seen FROM audiomuse_tasks "
            "WHERE failed_albums > 0 OR status IN ('FAILURE', 'FAILED', 'REVOKED')")]
        log_start = min(logged) if logged else None
        runs = [dict(r) for r in db.execute(
            "SELECT started, finished, processed FROM acoustic_runs WHERE processed > 0")
        ] if local_runs else []
        pending = [dict(r) for r in db.execute(
            "SELECT * FROM pending_samples WHERE at >= ? ORDER BY at", (first.timestamp(),))]
        credit = RunCredit(db, now)
        samples = [(r["at"], r["count"]) for r in db.execute(
            "SELECT at, count FROM audiomuse_samples WHERE at >= ? ORDER BY at",
            (first.timestamp() - 3600,))]

    # Local analysis: the real log where it exists, an even spread of each run before it.
    for key in keys:
        if key in logged:
            rows[key]["local"] = logged[key]
    for run in runs:
        begin, end = parse_time(run["started"]), parse_time(run["finished"]) or now
        if not begin or end <= begin:
            continue
        per_second = run["processed"] / (end - begin).total_seconds()
        cursor = begin
        while cursor < end:
            piece_end = min(end, floor_bucket(cursor) + step)
            key = hour_key(cursor)
            if key in rows and (log_start is None or key < log_start):
                rows[key]["local"] += per_second * (piece_end - cursor).total_seconds()
            cursor = piece_end
    # Failures: local files (logged, or spread over older runs), failed syncs, AudioMuse.
    for key in keys:
        if key in logged_failed:
            rows[key]["failed_local"] = logged_failed[key]
    for run in failed_runs:
        begin, end = parse_time(run["started"]), parse_time(run["finished"]) or now
        if begin and end > begin:
            key = hour_key(end)  # an old run's failures are counted when it ended
            if key in rows and (log_start is None or key < log_start):
                rows[key]["failed_local"] += run["failed"]
    for started in sync_failures:
        moment = parse_time(started)
        if moment and hour_key(moment) in rows:
            rows[hour_key(moment)]["failed_sync"] += 1
    for task in muse_failures:
        moment = parse_time(task["finished"]) or parse_time(task["last_seen"])
        if moment and hour_key(moment) in rows:
            rows[hour_key(moment)]["failed_audiomuse"] += max(1, task["failed_albums"] or 0)
    for row in rows.values():
        row["local"] = round(row["local"])
        row["failed"] = row["failed_local"] + row["failed_sync"] + row["failed_audiomuse"]

    # AudioMuse: growth of its total within each hour (from the last sample before it).
    previous = None
    for at, count in samples:
        moment = datetime.fromtimestamp(at, timezone.utc)
        key = hour_key(moment)
        if previous is not None and key in rows:
            rows[key]["audiomuse"] = (rows[key]["audiomuse"] or 0) + max(0, count - previous)
        elif key in rows and rows[key]["audiomuse"] is None:
            rows[key]["audiomuse"] = 0
        previous = count
    if samples:
        # Hours after the first sample with no new sample (e.g. a restart gap) count as 0 known.
        first_key = hour_key(datetime.fromtimestamp(samples[0][0], timezone.utc))
        for key in keys:
            if key >= first_key and rows[key]["audiomuse"] is None:
                rows[key]["audiomuse"] = 0

    # Pending: the last sample in each 15 minutes (a level, not a count of work done).
    # A sample taken while the per-track check was catching up has no AudioMuse count: it is
    # left out (the level before it carries forward) rather than drawn as a plunge to the
    # local count alone.
    muse_seen = False
    for sample in pending:
        if sample["audiomuse_done"] is None and muse_seen:
            continue
        muse_seen = muse_seen or sample["audiomuse_done"] is not None
        key = hour_key(datetime.fromtimestamp(sample["at"], timezone.utc))
        if key in rows:
            done = credit(sample["at"], sample["audiomuse_done"], sample["tracks"])
            counts = pending_counts(sample["tracks"], sample["local_done"], done)
            rows[key].update(pending=counts["total"], pending_local=counts["local"],
                             pending_audiomuse=counts["audiomuse"])
    # Carry the level forward between samples (e.g. while the server restarts).
    if pending:
        last = None
        for key in keys:
            if rows[key]["pending"] is not None:
                last = {k: rows[key][k] for k in ("pending", "pending_local", "pending_audiomuse")}
            elif last and key > hour_key(datetime.fromtimestamp(pending[0]["at"], timezone.utc)):
                rows[key].update(last)

    # Speeds right now, in songs per hour.
    running = running or {}
    recent = [(at, c) for at, c in samples if at >= now.timestamp() - 3600]
    audiomuse_rate = None
    if len(recent) >= 2 and recent[-1][0] > recent[0][0]:
        audiomuse_rate = round((recent[-1][1] - recent[0][1]) * 3600
                               / (recent[-1][0] - recent[0][0]))
    local_rate = running.get("local_rate")
    added_last_hour = sum(rows[k]["added"] for k in keys[-4:])
    return {
        "bucket_minutes": BUCKET_MINUTES,
        "points": [rows[k] for k in keys],
        "local_estimated_until": (log_start + ":00Z") if log_start else None,
        "pending_since": (datetime.fromtimestamp(pending[0]["at"], timezone.utc).isoformat()
                          if pending else None),
        "audiomuse_since": (datetime.fromtimestamp(samples[0][0], timezone.utc).isoformat()
                            if samples else None),
        "now": {
            "sync": {"running": bool(running.get("sync"))},
            "local": {"running": bool(running.get("local")),
                      "per_hour": round(local_rate) if local_rate is not None else None},
            "audiomuse": {"running": bool(running.get("audiomuse")),
                          "per_hour": audiomuse_rate,
                          "analysed": samples[-1][1] if samples else None},
            "added_last_hour": added_last_hour,
        },
    }
