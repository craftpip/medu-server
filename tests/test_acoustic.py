import json
import shutil
import wave

import httpx
import numpy as np
import pytest

from medu_server.acoustic import Acoustic, analyze, map_path
from medu_server.catalogue import Catalogue
from medu_server.config import Settings
from medu_server.experience import Experience


def test_path_mapping_component_boundary_traversal_and_symlinks(tmp_path):
    mapping = {"/srv/music": str(tmp_path / "music")}
    assert map_path("/srv/music/album/song.flac", mapping) == tmp_path / "music/album/song.flac"
    assert map_path("/srv/music-other/song.flac", mapping) is None
    assert map_path("/srv/music/../../secret", mapping) is None
    (tmp_path / "music").mkdir()
    (tmp_path / "music" / "escape").symlink_to(tmp_path)
    assert map_path("/srv/music/escape/secret", mapping) is None


def wav_file(path, frequency):
    samples = (np.sin(np.arange(32000) / 16000 * 2 * np.pi * frequency) * 16000).astype("<i2")
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(samples.tobytes())


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg not installed")
def test_real_decoder_features_are_finite_and_normalized(tmp_path):
    path = tmp_path / "tone.wav"
    wav_file(path, 440)
    vector = np.array(analyze(path, "ffmpeg"))
    assert len(vector) == 36
    assert np.isfinite(vector).all()
    assert np.linalg.norm(vector) == pytest.approx(1)


async def test_analysis_incremental_status_and_failed_files(tmp_path, monkeypatch):
    path = tmp_path / "song.wav"
    path.touch()
    settings = Settings("http://jf.test", database_path=tmp_path / "db.sqlite",
                        music_path_map={"/music": str(tmp_path)})
    calls = []

    def fake_analyze(path, ffmpeg):
        calls.append(path)
        return [1.0, 0.0]

    monkeypatch.setattr("medu_server.acoustic.analyze", fake_analyze)
    async with httpx.AsyncClient() as client:
        catalogue = Catalogue(settings, client)
        with catalogue.db() as db:
            for item_id, file in [("one", "song.wav"), ("missing", "absent.wav")]:
                db.execute("INSERT INTO tracks VALUES (?, ?, 0)",
                           (item_id, json.dumps({"Path": "/music/" + file})))
        acoustic = Acoustic(catalogue)
        acoustic.start()
        await acoustic.task
        assert acoustic.status()["last_run"]["processed"] == 1
        assert acoustic.status()["last_run"]["failed"] == 1
        acoustic.start()
        await acoustic.task
        assert len(calls) == 1 and acoustic.status()["last_run"]["skipped"] == 1


async def test_changed_audio_is_not_used_before_reanalysis(tmp_path, monkeypatch):
    file_a, file_b = tmp_path / "a.wav", tmp_path / "b.wav"
    file_a.write_bytes(b"a")
    file_b.write_bytes(b"b")
    settings = Settings("http://jf.test", database_path=tmp_path / "db.sqlite",
                        music_path_map={"/music": str(tmp_path)})
    monkeypatch.setattr("medu_server.acoustic.analyze", lambda path, ffmpeg: [1., 0.])
    async with httpx.AsyncClient() as client:
        catalogue = Catalogue(settings, client)
        with catalogue.db() as db:
            for item_id in ("a", "b"):
                db.execute("INSERT INTO tracks VALUES (?, ?, 0)",
                           (item_id, json.dumps({"Path": "/music/" + item_id + ".wav"})))
        acoustic = Acoustic(catalogue)
        acoustic.start()
        await acoustic.task
        assert await acoustic.similar("a", 10) == ["b"]
        file_b.write_bytes(b"changed")
        assert await acoustic.similar("a", 10) == []


async def test_listening_ignores_seek_and_pause_and_deduplicates_stop(tmp_path, monkeypatch):
    async with httpx.AsyncClient() as client:
        catalogue = Catalogue(Settings("http://jf.test", database_path=tmp_path / "db"), client)
        experience = Experience(catalogue)
        clock = [100.0]
        monkeypatch.setattr("medu_server.experience.time.time", lambda: clock[0])
        experience.capture("alice", "s", "song", "start", 0)
        clock[0] = 110
        experience.capture("alice", "s", "song", "progress", 10)
        clock[0] = 120
        experience.capture("alice", "s", "song", "progress", 200)  # seek
        clock[0] = 130
        experience.capture("alice", "s", "song", "progress", 210, paused=True)
        clock[0] = 140
        experience.capture("alice", "s", "song", "stop", 220)
        experience.capture("alice", "s", "song", "stop", 220)
        with catalogue.db() as db:
            rows = db.execute("SELECT * FROM events").fetchall()
        assert len(rows) == 1 and rows[0]["listened"] == 20


async def test_catalogue_atomic_snapshot_and_server_identity_guard(tmp_path):
    async def upstream(request):
        if request.url.path.endswith("AuthenticateByName"):
            return httpx.Response(200, json={"AccessToken": "svc", "User": {"Id": "svc"}})
        if request.url.path.endswith("Logout"):
            return httpx.Response(204)
        if request.url.params["StartIndex"] == "0":
            return httpx.Response(200, json={"Items": [{"Id": "new"}], "TotalRecordCount": 2})
        return httpx.Response(503)

    settings = Settings("http://jf.test", jellyfin_username="svc", jellyfin_password="pw",
                        database_path=tmp_path / "db", catalogue_page_size=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        catalogue = Catalogue(settings, client)
        with catalogue.db() as db:
            db.execute("INSERT INTO tracks VALUES ('old', '{}', 0)")
        catalogue.start()
        await catalogue.task
        with catalogue.db() as db:
            assert [row[0] for row in db.execute("SELECT item_id FROM tracks")] == ["old"]
        assert catalogue.status()["last_run"]["state"] == "failed"
        with pytest.raises(ValueError, match="separate DATABASE_PATH"):
            Catalogue(Settings("http://other.test", database_path=tmp_path / "db"), client)


@pytest.mark.parametrize("second_page", [
    {"Items": [], "TotalRecordCount": 2},
    {"Items": [{"Id": "new"}], "TotalRecordCount": 2},
    {"Items": [{"Id": "other"}], "TotalRecordCount": 1},
])
async def test_catalogue_inconsistent_pages_never_delete_previous_snapshot(tmp_path, second_page):
    async def upstream(request):
        if request.url.path.endswith("AuthenticateByName"):
            return httpx.Response(200, json={"AccessToken": "svc", "User": {"Id": "svc"}})
        if request.url.path.endswith("Logout"):
            return httpx.Response(204)
        if request.url.params["StartIndex"] == "0":
            return httpx.Response(200, json={"Items": [{"Id": "new"}], "TotalRecordCount": 2})
        return httpx.Response(200, json=second_page)

    settings = Settings("http://jf.test", jellyfin_username="svc", jellyfin_password="pw",
                        database_path=tmp_path / "db", catalogue_page_size=1)
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        catalogue = Catalogue(settings, client)
        with catalogue.db() as db:
            db.execute("INSERT INTO tracks VALUES ('old', '{}', 0)")
        catalogue.start()
        await catalogue.task
        with catalogue.db() as db:
            assert [row[0] for row in db.execute("SELECT item_id FROM tracks")] == ["old"]
        assert catalogue.status()["last_run"]["state"] == "failed"


async def test_sync_notifies_followup_only_after_success(tmp_path):
    called = []

    async def upstream(request):
        if request.url.path.endswith("AuthenticateByName"):
            return httpx.Response(200, json={"AccessToken": "svc", "User": {"Id": "svc"}})
        if request.url.path.endswith("Logout"):
            return httpx.Response(204)
        return httpx.Response(200, json={"Items": [{"Id": "one"}], "TotalRecordCount": 1})

    settings = Settings("http://jf.test", jellyfin_username="svc", jellyfin_password="pw",
                        database_path=tmp_path / "db")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        catalogue = Catalogue(settings, client)
        catalogue.on_complete = lambda: called.append(catalogue.status()["last_run"]["state"])
        catalogue.start()
        await catalogue.task
        assert called == ["completed"]


async def test_interrupted_analysis_resumes_on_startup(tmp_path, monkeypatch):
    from medu_server import acoustic as acoustic_module
    from medu_server.app import create_app
    from medu_server.catalogue import Catalogue
    from medu_server.config import Settings

    monkeypatch.setattr(acoustic_module.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    config = Settings(jellyfin_url="http://jellyfin.test", database_path=tmp_path / "db.sqlite3",
                      music_path_map={"/srv": str(tmp_path)})
    with Catalogue(config, None).db() as db:
        db.executescript(
            "CREATE TABLE IF NOT EXISTS acoustic_runs (id INTEGER PRIMARY KEY, state TEXT, "
            "started TEXT, finished TEXT, processed INTEGER DEFAULT 0, "
            "skipped INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, error TEXT);"
            "INSERT INTO acoustic_runs(state, started) VALUES ('running', 'then');"
        )
    app = create_app(config)
    async with app.router.lifespan_context(app):
        assert app.state.acoustic.task is not None
        await app.state.acoustic.task
        with app.state.catalogue.db() as db:
            runs = [r["state"] for r in db.execute("SELECT state FROM acoustic_runs ORDER BY id")]
    assert runs == ["interrupted", "completed"]


async def test_shutdown_marks_run_resumable_but_operator_stop_does_not(tmp_path, monkeypatch):
    import asyncio

    from medu_server import acoustic as acoustic_module
    from medu_server.app import create_app
    from medu_server.config import Settings

    monkeypatch.setattr(acoustic_module.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    config = Settings(jellyfin_url="http://jellyfin.test", database_path=tmp_path / "db.sqlite3",
                      music_path_map={"/srv": str(tmp_path)})
    for operator_stop, expected in ((False, "interrupted"), (True, "cancelled")):
        app = create_app(config)
        async with app.router.lifespan_context(app):
            acoustic = app.state.acoustic
            with app.state.catalogue.db() as db:
                db.execute("INSERT OR REPLACE INTO tracks VALUES ('t', '{}', 0)")
            if acoustic.task:
                await acoustic.task
            acoustic.start()
            if operator_stop:
                acoustic.stopping = True
                await asyncio.gather(acoustic.task, return_exceptions=True)
        with app.state.catalogue.db() as db:
            state = db.execute("SELECT state FROM acoustic_runs ORDER BY id DESC").fetchone()[0]
        assert state == expected


def test_failed_files_are_held_with_a_reason_until_retried(tmp_path, monkeypatch):
    import asyncio
    import json

    from medu_server import acoustic as acoustic_module
    from medu_server.acoustic import Acoustic
    from medu_server.catalogue import Catalogue
    from medu_server.config import Settings

    monkeypatch.setattr(acoustic_module.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    calls = []

    def fake_analyze(path, ffmpeg):
        calls.append(path.name)
        if path.name == "bad.mp3":
            raise ValueError("Silent or invalid audio")
        return [1.0, 0.0]

    monkeypatch.setattr(acoustic_module, "analyze", fake_analyze)
    monkeypatch.setattr(acoustic_module, "diagnose", lambda path, ffmpeg: "Header missing")
    for name in ("good.mp3", "bad.mp3"):
        (tmp_path / name).write_bytes(b"x")
    settings = Settings("http://jf.test", database_path=tmp_path / "db",
                        music_path_map={"/srv": str(tmp_path)})
    catalogue = Catalogue(settings, None)
    acoustic = Acoustic(catalogue)
    with catalogue.db() as db:
        for item, name in (("g", "good.mp3"), ("b", "bad.mp3")):
            db.execute("INSERT INTO tracks VALUES (?, ?, 0)",
                       (item, json.dumps({"Name": name, "Path": f"/srv/{name}"})))

    async def run():
        acoustic.start()
        await acoustic.task

    asyncio.run(run())
    [failure] = acoustic.failures()
    assert failure["item_id"] == "b" and failure["reason"] == "The audio is silent"
    assert failure["detail"] == "Header missing" and failure["attempts"] == 1
    # The next run doesn't retry it (nor re-analyse the unchanged good file).
    calls.clear()
    asyncio.run(run())
    assert calls == [] and acoustic.status()["last_run"]["held"] == 1
    # Retry releases it and tries again; it fails again and is held again.
    async def retry():
        result = acoustic.retry(["b"])
        await acoustic.task
        return result
    assert asyncio.run(retry())["released"] == 1
    assert calls == ["bad.mp3"] and acoustic.failures()[0]["attempts"] == 1
    # A removed track takes its failure with it.
    with catalogue.db() as db:
        db.execute("DELETE FROM tracks WHERE item_id='b'")
    asyncio.run(run())
    assert acoustic.failures() == []


def test_delete_failed_only_touches_failed_files_inside_the_music_folders(tmp_path, monkeypatch):
    import json

    from medu_server import acoustic as acoustic_module
    from medu_server.acoustic import Acoustic
    from medu_server.catalogue import Catalogue
    from medu_server.config import Settings

    monkeypatch.setattr(acoustic_module.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    music = tmp_path / "music"
    music.mkdir()
    (music / "bad.mp3").write_bytes(b"x")
    (music / "good.mp3").write_bytes(b"x")
    outside = tmp_path / "secret.txt"
    outside.write_text("keep")
    settings = Settings("http://jf.test", database_path=tmp_path / "db",
                        music_path_map={"/srv": str(music)})
    catalogue = Catalogue(settings, None)
    acoustic = Acoustic(catalogue)
    with catalogue.db() as db:
        for item, path in (("b", "/srv/bad.mp3"), ("g", "/srv/good.mp3"), ("x", "/srv/../secret.txt")):
            db.execute("INSERT INTO tracks VALUES (?, ?, 0)", (item, json.dumps({"Path": path})))
        for item in ("b", "x"):
            db.execute("INSERT INTO acoustic_failures(item_id, reason, first_failed, last_failed) "
                       "VALUES (?, 'r', 't', 't')", (item,))
    results = acoustic.delete_failed(["b", "g", "x"])
    assert results == {"b": "deleted", "g": "not a failed file", "x": "outside the music folders"}
    assert not (music / "bad.mp3").exists() and (music / "good.mp3").exists() and outside.exists()
    assert acoustic.delete_failed(["b"]) == {"b": "already deleted"}
    # Gone from the list at once, but still held so a run doesn't report the missing file.
    assert [f["item_id"] for f in acoustic.failures()] == ["x"]
    assert acoustic.held_count() == 2
    # A deleted file is never released for retry.
    assert acoustic.retry(["b"]) == {"released": 0, "run_id": None}


def test_effective_map_adds_reachable_library_folders(tmp_path):
    from medu_server.acoustic import effective_map
    first, second = tmp_path / "music", tmp_path / "music-lib"
    first.mkdir()
    second.mkdir()
    explicit = {str(first): str(first)}
    mapping = effective_map(explicit, [str(first), str(second), str(tmp_path / "gone")])
    # A sibling whose name merely starts with a mapped folder is its own library.
    assert mapping == {str(first): str(first), str(second): str(second)}
    assert map_path(str(second / "a/song.flac"), mapping) == second / "a/song.flac"
    assert effective_map({"/srv": str(tmp_path)}, [str(first)]) == {"/srv": str(tmp_path)} | {
        str(first): str(first)}
    assert effective_map({str(tmp_path): str(tmp_path)}, [str(first)]) == {
        str(tmp_path): str(tmp_path)}


def test_release_found_retries_files_that_are_reachable_now(tmp_path):
    import json as _json

    import httpx as _httpx

    from medu_server.catalogue import Catalogue
    from medu_server.config import Settings as _Settings
    library = tmp_path / "music-lib"
    library.mkdir()
    (library / "song.flac").write_bytes(b"x")
    settings = _Settings(jellyfin_url="http://jf", database_path=tmp_path / "c.db")
    catalogue = Catalogue(settings, _httpx.AsyncClient())
    acoustic = Acoustic(catalogue)
    assert not acoustic.available or acoustic.path_map == {}
    with catalogue.db() as db:
        for item, path in (("a" * 32, library / "song.flac"), ("b" * 32, library / "gone.flac")):
            db.execute("INSERT INTO tracks VALUES (?,?,1)",
                       (item, _json.dumps({"Path": str(path)})))
            db.execute("INSERT INTO acoustic_failures(item_id, reason, first_failed, last_failed) "
                       "VALUES (?, 'File not found on disk', 'x', 'x')", (item,))
    catalogue.set_meta("music_library_roots", _json.dumps([str(library)]))
    assert acoustic.path_map == {str(library): str(library)}
    assert acoustic.libraries() == [{"folder": str(library), "reachable": True}]
    assert acoustic.release_found(acoustic.path_map) == 1
    with catalogue.db() as db:
        assert [r[0] for r in db.execute("SELECT item_id FROM acoustic_failures")] == ["b" * 32]
