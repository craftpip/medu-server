"""The status page's analysis-progress chart: counts per 15 minutes and what runs now."""
import json
from datetime import datetime, timedelta, timezone

from medu_server import activity
from medu_server.catalogue import Catalogue
from medu_server.config import Settings

NOW = datetime(2026, 11, 24, 12, 7, tzinfo=timezone.utc)


def catalogue(tmp_path):
    return Catalogue(Settings("http://jf.test", database_path=tmp_path / "db"), None)


def point(data, at):
    return next(p for p in data["points"] if p["at"] == at)


def test_seven_days_of_15_minute_points_ending_now(tmp_path):
    data = activity.progress(catalogue(tmp_path), 7, now=NOW)
    assert len(data["points"]) == 7 * 96
    assert data["points"][-1]["at"] == "2026-11-24T12:00:00Z"
    assert data["points"][0]["at"] == "2026-11-17T12:15:00Z"


def test_added_by_jellyfin_date(tmp_path):
    c = catalogue(tmp_path)
    with c.db() as db:
        for i, created in enumerate(["2026-11-24T11:50:01.1234567Z", "2026-11-24T11:59:00.0000000Z",
                                     "2026-11-24T12:01:00Z", "2026-09-01T00:00:00Z", "junk"]):
            db.execute("INSERT INTO tracks VALUES (?, ?, 1)",
                       (str(i), json.dumps({"DateCreated": created})))
    data = activity.progress(c, 7, now=NOW)
    assert point(data, "2026-11-24T11:45:00Z")["added"] == 2
    assert point(data, "2026-11-24T12:00:00Z")["added"] == 1
    assert data["now"]["added_last_hour"] == 3


def test_local_work_log_and_failures(tmp_path):
    c = catalogue(tmp_path)
    for _ in range(3):
        activity.count_work(c, "local", now=NOW)
    activity.count_work(c, "local_failed", now=NOW)
    with c.db() as db:
        db.execute("INSERT INTO runs(state, started, count) VALUES ('failed', ?, 0)",
                   (NOW.isoformat(),))
    p = point(activity.progress(c, 7, now=NOW), "2026-11-24T12:00:00Z")
    assert p["local"] == 3 and p["failed_local"] == 1 and p["failed_sync"] == 1 and p["failed"] == 2


def test_audiomuse_growth_unknown_before_first_sample(tmp_path):
    c = catalogue(tmp_path)
    activity.record_audiomuse_count(c, 100, now=NOW - timedelta(minutes=30))
    activity.record_audiomuse_count(c, 130, now=NOW - timedelta(minutes=20))
    activity.record_audiomuse_count(c, 160, now=NOW)
    activity.record_audiomuse_count(c, None, now=NOW)  # ignored
    data = activity.progress(c, 7, now=NOW, running={"audiomuse": True})
    assert point(data, "2026-11-24T11:30:00Z")["audiomuse"] == 0
    assert point(data, "2026-11-24T11:45:00Z")["audiomuse"] == 30
    assert point(data, "2026-11-24T12:00:00Z")["audiomuse"] == 30
    assert point(data, "2026-11-24T11:15:00Z")["audiomuse"] is None
    assert data["now"]["audiomuse"] == {"running": True, "per_hour": 120, "analysed": 160}


def test_old_local_runs_are_spread_over_their_run_time(tmp_path):
    c = catalogue(tmp_path)
    start = datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)
    with c.db() as db:
        db.execute("CREATE TABLE acoustic_runs (id INTEGER PRIMARY KEY, state TEXT, started TEXT, "
                   "finished TEXT, processed INTEGER, skipped INTEGER, failed INTEGER, error TEXT)")
        db.execute("INSERT INTO acoustic_runs(state, started, finished, processed, skipped, failed) "
                   "VALUES ('completed', ?, ?, 40, 0, 0)",
                   (start.isoformat(), (start + timedelta(hours=1)).isoformat()))
    data = activity.progress(c, 7, now=NOW)
    assert [point(data, f"2026-11-24T10:{m:02}:00Z")["local"] for m in (0, 15, 30, 45)] == [10] * 4


def test_pending_counts_per_step_and_overall():
    assert activity.pending_counts(100, 90, 70) == {"local": 10, "audiomuse": 30, "total": 30}
    assert activity.pending_counts(100, 100, None) == {"local": 0, "audiomuse": None, "total": 0}
    assert activity.pending_counts(100, None, 120) == {"local": None, "audiomuse": 0, "total": 0}
    assert activity.pending_counts(None, 1, 1)["total"] is None


def test_pending_line_is_the_level_and_carries_forward(tmp_path):
    c = catalogue(tmp_path)
    activity.record_pending(c, 100, 60, 50, now=NOW - timedelta(minutes=50))
    activity.record_pending(c, 100, 80, 55, now=NOW - timedelta(minutes=40))
    activity.record_pending(c, 100, 100, 90, now=NOW)
    data = activity.progress(c, 1, now=NOW)
    assert point(data, "2026-11-24T11:00:00Z")["pending"] is None  # before the first sample
    p = point(data, "2026-11-24T11:15:00Z")  # last sample in that slot wins
    assert (p["pending"], p["pending_local"], p["pending_audiomuse"]) == (45, 20, 45)
    assert point(data, "2026-11-24T11:45:00Z")["pending"] == 45  # carried forward
    assert point(data, "2026-11-24T12:00:00Z")["pending"] == 10
    assert data["pending_since"].startswith("2026-11-24T11:17")


async def test_audiomuse_coverage_is_exact_per_track_and_never_guesses(tmp_path):
    c = catalogue(tmp_path)
    with c.db() as db:
        for i in ("a", "b", "c", "d"):
            db.execute("INSERT INTO tracks VALUES (?, ?, 1)",
                       (i, json.dumps({"Name": f"Song {i}", "Path": f"/m/Folder {i}/{i}.mp3"})))

    class Muse:
        answers = {"a": True, "b": True, "c": False, "d": None}  # d: AudioMuse didn't answer

        async def knows(self, item_id):
            return self.answers[item_id]

    muse = Muse()
    await activity.check_audiomuse(c, muse)
    cov = activity.audiomuse_coverage(c)
    # d is unchecked, so the total is not claimed yet.
    assert (cov["checked"], cov["known"], cov["complete"]) == (3, 2, False)
    muse.answers["d"] = True
    await activity.check_audiomuse(c, muse)
    cov = activity.audiomuse_coverage(c)
    assert (cov["known"], cov["missing_count"], cov["complete"]) == (3, 1, True)
    assert cov["missing"] == [{"name": "Song c", "folder": "Folder c", "added": None}]
    # Once analysed, a missing track is picked up on the next round.
    muse.answers["c"] = True
    await activity.check_audiomuse(c, muse)
    assert activity.audiomuse_coverage(c)["missing_count"] == 0
    # A track that left the library leaves the counts.
    with c.db() as db:
        db.execute("DELETE FROM tracks WHERE item_id='a'")
    await activity.check_audiomuse(c, muse)
    assert activity.audiomuse_coverage(c)["tracks"] == 3


async def test_knows_reads_not_found_as_no_and_errors_as_unknown():
    import httpx

    from medu_server.audiomuse import AudioMuse
    from medu_server.config import Settings

    replies = {"yes": (200, [{"item_id": "x"}]), "no": (404, {}), "empty": (200, []),
               "down": (503, {})}
    transport = httpx.MockTransport(lambda req: httpx.Response(
        replies[req.url.params["item_id"]][0], json=replies[req.url.params["item_id"]][1]))
    async with httpx.AsyncClient(transport=transport) as client:
        muse = AudioMuse(Settings("http://jf.test", audiomuse_url="http://muse.test"), client)
        assert [await muse.knows(i) for i in ("yes", "no", "empty", "down")] == \
            [True, False, False, None]


def test_a_missing_audiomuse_count_is_a_gap_not_a_plunge(tmp_path):
    # While the per-track check catches up on new tracks there is no AudioMuse count; the
    # chart used to fall to the local count alone (2475 -> 47 -> 2528).
    c = catalogue(tmp_path)
    activity.record_pending(c, 3000, 3000, 500, now=NOW - timedelta(minutes=50))
    activity.record_pending(c, 3050, 3000, None, now=NOW - timedelta(minutes=35))
    activity.record_pending(c, 3050, 3050, 490, now=NOW)
    data = activity.progress(c, 1, now=NOW)
    assert point(data, "2026-11-24T11:15:00Z")["pending"] == 2500
    assert point(data, "2026-11-24T11:30:00Z")["pending"] == 2500  # carried, not 50
    assert point(data, "2026-11-24T12:00:00Z")["pending"] == 2560


def test_pending_falls_while_audiomuse_runs_not_all_at_once_after(tmp_path):
    # AudioMuse's per-song lookup only finds songs once its run has ended, so the exact count
    # stands still for hours and then jumps. Its run's own progress is credited meanwhile.
    c = catalogue(tmp_path)
    start = NOW - timedelta(hours=3)
    with c.db() as db:
        db.execute("INSERT INTO audiomuse_tasks(task_id, task_type, status, first_seen, last_seen, "
                   "started, finished) VALUES ('t', 'main_analysis', 'PROGRESS', ?, ?, ?, NULL)",
                   (start.isoformat(), start.isoformat(), start.isoformat()))
    activity.record_audiomuse_count(c, 800, now=start - timedelta(minutes=5))
    activity.record_pending(c, 2000, 2000, 1000, now=start - timedelta(minutes=5))
    activity.record_audiomuse_count(c, 1200, now=NOW - timedelta(hours=1))
    activity.record_pending(c, 2000, 2000, 1000, now=NOW - timedelta(hours=1))
    # 400 songs analysed, at 1.25 copies per song (1000 known tracks / 800 songs): 500 tracks.
    assert point(activity.progress(c, 1, now=NOW), "2026-11-24T11:00:00Z")["pending"] == 500
    # Never past the library, and the exact count wins once it is higher.
    activity.record_pending(c, 2000, 2000, 1900, now=NOW)
    assert point(activity.progress(c, 1, now=NOW), "2026-11-24T12:00:00Z")["pending"] == 100
