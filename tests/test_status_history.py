"""The status page's history: recent catalogue runs and the AudioMuse tasks this server has seen."""
from medu_server.catalogue import Catalogue
from medu_server.config import Settings


def catalogue(tmp_path):
    return Catalogue(Settings("http://jf.test", database_path=tmp_path / "db"), None)


def task(task_id, status, running=60.0, message="Albums 1/2", failed=None):
    return {"task_id": task_id, "task_type": "main_analysis", "status": status, "message": message,
            "running_seconds": running, "failed_albums": failed}


def test_audiomuse_task_seen_running_gets_a_start_and_a_finish(tmp_path):
    c = catalogue(tmp_path)
    [row] = c.record_audiomuse(task("t1", "RUNNING", running=600))
    assert row["started"] and row["finished"] is None and row["status"] == "RUNNING"
    [row] = c.record_audiomuse(task("t1", "SUCCESS", running=900, message="Albums 2/2", failed=1))
    assert row["finished"] and row["status"] == "SUCCESS" and row["failed_albums"] == 1
    assert row["message"] == "Albums 2/2" and row["started"] < row["finished"]


def test_audiomuse_task_first_seen_finished_has_no_invented_times(tmp_path):
    c = catalogue(tmp_path)
    [row] = c.record_audiomuse(task("old", "SUCCESS"))
    assert row["started"] is None and row["finished"] is None and row["first_seen"]
    # Seeing it again doesn't invent a finish time either.
    [row] = c.record_audiomuse(task("old", "SUCCESS"))
    assert row["finished"] is None


def test_history_is_newest_first_and_keeps_ten(tmp_path):
    c = catalogue(tmp_path)
    for i in range(12):
        history = c.record_audiomuse(task(f"t{i:02}", "SUCCESS"))
    assert len(history) == 10 and history[0]["task_id"] == "t11"
    assert c.record_audiomuse(None)[0]["task_id"] == "t11"


def test_catalogue_status_lists_recent_runs(tmp_path):
    c = catalogue(tmp_path)
    with c.db() as db:
        for i in range(12):
            day = f"2026-11-{i + 1:02}"
            db.execute("INSERT INTO runs (state, started, finished, count) VALUES (?,?,?,?)",
                       ("completed", f"{day}T00:00:00+00:00", f"{day}T00:01:00+00:00", i))
    status = c.status()
    assert len(status["recent"]) == 10 and status["recent"][0]["count"] == 11
    assert status["last_run"]["count"] == 11


async def test_sync_records_what_changed_and_runs_follow_ups(tmp_path):
    import httpx
    library = {"ids": ["a", "b"]}

    def handle(request):
        if request.url.path == "/Users/AuthenticateByName":
            return httpx.Response(200, json={"AccessToken": "t", "User": {"Id": "indexer"}})
        if request.url.path == "/Users/indexer/Items":
            items = [{"Id": i, "Name": i, "Path": f"/m/{i}.flac"} for i in library["ids"]]
            return httpx.Response(200, json={"Items": items, "TotalRecordCount": len(items)})
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        c = Catalogue(Settings("http://jf.test", database_path=tmp_path / "db",
                               jellyfin_username="indexer", jellyfin_password="pw"), client)
        seen = []
        c.after_sync.append(lambda run: seen.append((run["added"], run["removed"])))
        c.start()
        await c.task
        library["ids"] = ["b", "c", "d"]
        c.start()
        await c.task
    assert seen == [(2, 0), (2, 1)]
    assert [(r["added"], r["removed"]) for r in c.status()["recent"]] == [(2, 1), (2, 0)]


def test_audiomuse_after_sync_setting_is_saved(tmp_path):
    c = catalogue(tmp_path)
    assert c.meta("audiomuse_after_sync") is None
    c.set_meta("audiomuse_after_sync", "1")
    assert c.meta("audiomuse_after_sync") == "1"
