"""MĒDU FM's radio jockey and ads, against a pretend ComfyUI, language model and SearXNG."""
import asyncio
import io
import json
import math
import shutil
import struct
import wave
from contextlib import asynccontextmanager

import httpx
import pytest

from medu_server.app import create_app
from medu_server.config import Settings
from tests.test_fm import ADMIN, OnAir, make

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs FFmpeg")

WORDS_PER_SECOND = 2.5  # how fast the pretend voice speaks


def tone(seconds, rate=24000):
    """A WAV of a quiet tone, as ComfyUI would save speech."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 8)))
                               for i in range(int(seconds * rate))))
    return out.getvalue()


class Studio(OnAir):
    """Jellyfin and AudioMuse (OnAir), plus ComfyUI, a language model and SearXNG."""

    def __init__(self):
        super().__init__()
        self.prompts, self.chats, self.searches, self.uploads = [], [], [], []
        self.jobs = {}
        self.nodes = {"FB_Qwen3TTSVoiceDesign": {}, "FB_Qwen3TTSVoiceClone": {},
                      "ChatterboxMTLTTS": {}, "SeedVCRun": {}}
        self.say = None  # what the language model says, if not the default
        self.llm_down = False
        self.frees = 0
        self.refuse = None  # a graph ComfyUI refuses, if any

    async def handle(self, request):
        host, path = request.url.host, request.url.path
        if host == "comfy.test":
            if path == "/object_info":
                return httpx.Response(200, json=self.nodes)
            if path == "/prompt":
                graph = json.loads(await request.aread())["prompt"]
                self.prompts.append(graph)
                job = f"job{len(self.prompts)}"
                saves = sorted(k for k, n in graph.items() if n["class_type"] == "SaveAudio")
                if self.refuse and self.refuse(graph):
                    return httpx.Response(400, json={"error": "refused"})
                music = {k: n["inputs"]["seconds"] for k, n in graph.items()
                         if n["class_type"] == "EmptyAceStep1.5LatentAudio"}

                def said(save):  # what the node a save saves says
                    node = graph[graph[save]["inputs"]["audio"][0]]["inputs"]
                    text = (node.get("target_text") or node.get("text")
                            or node.get("script") or "")
                    text = " ".join(w for w in text.split() if not w.endswith(":"))
                    return max(1.0, len(text.split()) / WORDS_PER_SECOND)
                self.jobs[job] = ([music[k] for k in sorted(music)] if music
                                  else [said(save) for save in saves])
                self.jobs[job + "saves"] = saves
                return httpx.Response(200, json={"prompt_id": job})
            if path.startswith("/history/"):
                job = path.rsplit("/", 1)[1]
                return httpx.Response(200, json={job: {
                    "status": {"status_str": "success"},
                    "outputs": {save: {"audio": [{"filename": f"{job}-{n}.wav",
                                                  "subfolder": "medu_fm", "type": "output"}]}
                                for n, save in enumerate(self.jobs[job + "saves"])}}})
            if path == "/view":
                job, n = request.url.params["filename"].split(".")[0].split("-")
                return httpx.Response(200, content=tone(self.jobs[job][int(n)]))
            if path == "/free":
                self.frees += 1
                return httpx.Response(200, json={})
            if path == "/upload/image":
                self.uploads.append(await request.aread())
                return httpx.Response(200, json={"name": "voice.flac", "subfolder": "medu_fm"})
        if host == "llm.test":
            if self.llm_down:
                return httpx.Response(500, text="down")
            if path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "local-model"}]})
            body = json.loads(await request.aread())
            self.chats.append(body)
            assert request.headers["authorization"] == "Bearer sk-secret"
            words = 30
            for line in body["messages"][0]["content"].split("\n"):
                if "words (" in line or "about" in line:
                    for part in line.split():
                        if part.isdigit():
                            words = int(part)
                            break
            filler = ["groove"] * max(1, words - 3)
            filler = [w + ("," if n % 5 == 4 else "") for n, w in enumerate(filler)]
            said = self.say or ("<think>plan it</think>RJ: Hey night owls, "
                                + " ".join(filler) + ".")
            return httpx.Response(200, json={"choices": [{"message": {"content": said}}]})
        if host == "nav.test":
            assert request.headers["authorization"] == "Bearer nvg_test"
            body = json.loads(await request.aread())
            assert body["params"]["name"] == "web_search"
            self.searches.append(body["params"]["arguments"]["queries"][0])
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": [
                {"type": "text", "text": "**Query:** x\n1. [Robot vacuums now write poetry]"
                                         "(https://news.example/robots) Owners baffled."}]}})
        if host == "search.test":
            self.searches.append(request.url.params["q"])
            return httpx.Response(200, json={"results": [
                {"title": "Spice Garden, best biryani", "url": "https://spice.example",
                 "content": "Open late, family biryani for four, Koramangala 5th block."}]})
        return await super().handle(request)


@asynccontextmanager
async def studio(tmp_path):
    world = Studio()
    config = Settings(jellyfin_url="http://jellyfin.test",
                      database_path=tmp_path / "catalogue.sqlite3",
                      audiomuse_url="http://muse.test", audiomuse_token="backend-only-secret",
                      audiomuse_server="home-jellyfin")
    app = create_app(config, transport=httpx.MockTransport(world.handle))
    async with app.router.lifespan_context(app):
        app.state.ai.poll = 0
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://gateway.test",
                                     headers={"X-Emby-Token": "alice-token"}) as client:
            yield world, app, client


async def set_up(client, search=False):
    body = {"llm": {"url": "http://llm.test", "model": "local-model", "key": "sk-secret"},
            "comfyui": {"url": "http://comfy.test"}}
    if search:
        body["search"] = {"provider": "searxng", "url": "http://search.test"}
    response = await client.put("/backend/v1/admin/fm/ai", headers=ADMIN, json=body)
    assert response.status_code == 200, response.text
    voice = await client.post("/backend/v1/admin/fm/voices", headers=ADMIN, json={
        "name": "Sam", "description": "A warm, upbeat late-night FM host."})
    assert voice.status_code == 201, voice.text
    return voice.json()


async def test_settings_keep_keys_secret_and_list_comfyuis_speech_models(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        assert (await client.get("/backend/v1/admin/fm/ai")).status_code == 403
        await set_up(client)
        settings = (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()
        assert "sk-secret" not in json.dumps(settings)
        assert settings["llm"]["key_set"] and settings["ready"]["voices"] == 1
        # Saving without a key keeps the one stored.
        await client.put("/backend/v1/admin/fm/ai", headers=ADMIN,
                         json={"llm": {"url": "http://llm.test", "model": "local-model"}})
        check = (await client.post("/backend/v1/admin/fm/ai/check", headers=ADMIN)).json()
        assert check["llm"]["ok"] and check["llm"]["models"] == ["local-model"]
        engines = {e["id"]: e["ready"] for e in check["comfyui"]["engines"]}
        assert engines == {"qwen": True, "chatterbox": True, "indic_parler": False, "voxcpm": False, "chatterbox_turbo": False}
        assert check["comfyui"]["recommended"] == "qwen"
        assert check["comfyui"]["others"] == ["Seed-VC (voice conversion, not text to speech)"]
        # The voice was designed, its take sent back to ComfyUI as its reference.
        assert world.prompts[0]["1"]["class_type"] == "FB_Qwen3TTSVoiceDesign"
        assert world.uploads
        voice = settings["voices"][0]
        sample = await client.get(f"/backend/v1/admin/fm/voices/{voice['id']}/audio",
                                  headers=ADMIN)
        assert sample.status_code == 200 and sample.headers["content-type"] == "audio/mpeg"


async def test_the_rj_talks_between_songs_and_everyone_hears_the_link(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        voice = await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1", frequency="98.3",
                             description="Late night grooves",
                             rj={"enabled": True, "name": "RJ Sam", "style": "late_night",
                                 "every": 2, "seconds": 12, "voice_id": voice["id"],
                                 "kinds": ["link", "time_check"]})
        assert station["rj"]["name"] == "RJ Sam"
        heard = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        plan = [heard["now"], *heard["next"]]
        links = [e for e in plan if e["item"].get("MeduFm")]
        assert links, plan
        # A link after every two songs (the first song is the one tuned in to).
        kinds = ["link" if e["item"].get("MeduFm") else "song" for e in plan]
        assert "song,song,link" in ",".join(kinds)
        link = links[0]
        assert link["seconds"] == 12 and link["item"]["Name"] == "RJ Sam"
        assert link["item"]["Artists"] == ["98.3 Night FM"]
        await app.state.fm.settle()
        # The language model was told who it is, and about the songs either side.
        chat = world.chats[-1]
        assert "RJ Sam" in chat["messages"][0]["content"]
        assert "98.3 Night FM" in chat["messages"][0]["content"]
        assert "Playing next" in chat["messages"][1]["content"]
        # Spoken from the voice's reference, then fitted to its slot exactly.
        clone = world.prompts[-1]["2"]
        assert clone["class_type"] == "FB_Qwen3TTSVoiceClone"
        assert clone["inputs"]["ref_text"] and "think" not in clone["inputs"]["target_text"]
        assert not clone["inputs"]["target_text"].startswith("RJ:")
        audio = await client.get(f"/Audio/{link['item']['Id']}/universal?container=mp3")
        assert audio.status_code == 200 and audio.headers["content-type"] == "audio/mpeg"
        length = await app.state.ai.audio_length(audio.content)
        assert abs(length - 12) < 0.15, length
        # Its playback reports don't reach Jellyfin and aren't listening history.
        report = await client.post("/Sessions/Playing", json={"ItemId": link["item"]["Id"]})
        assert report.status_code == 204
        assert (await client.get(f"/Items/{link['item']['Id']}/Images/Primary")
                ).status_code == 404


async def test_a_link_still_plays_as_names_when_the_language_model_is_down(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        world.llm_down = True
        station = await make(client, source="playlist", playlist_id="p1", name="Midnight FM",
                             rj={"enabled": True, "every": 1, "seconds": 10})
        response = await client.post(f"/backend/v1/admin/fm/{station['id']}/sample",
                                     headers=ADMIN, json={"kind": "link"})
        assert response.status_code == 200, response.text
        sample = response.json()
        assert "Midnight FM" in sample["text"] and sample["text"].startswith("That was")
        audio = await client.get(sample["audio"], headers=ADMIN)
        assert audio.status_code == 200


async def test_too_long_a_link_is_written_again_shorter(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1",
                             rj={"enabled": True, "every": 1, "seconds": 8})
        world.say = " ".join(["word,"] * 60)  # 24 seconds at the pretend voice's pace
        chats = len(world.chats)
        await client.post(f"/backend/v1/admin/fm/{station['id']}/sample", headers=ADMIN,
                          json={})
        asked = [c["messages"][0]["content"] for c in world.chats[chats:]]
        assert len(asked) >= 2 and "about 21 words" in asked[0]
        assert any(f"about {n} words" in asked[1] for n in range(6, 21))


async def test_ads_from_a_web_search_air_in_ad_breaks_on_the_rundown(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        voice = await set_up(client, search=True)
        made = await client.post("/backend/v1/admin/fm/ads", headers=ADMIN, json={
            "name": "Spice Garden", "kind": "search", "query": "best biryani Koramangala",
            "brief": "Spice Garden restaurant", "seconds": 20, "voice_id": voice["id"]})
        assert made.status_code == 201, made.text
        written = await client.post("/backend/v1/admin/fm/ads", headers=ADMIN, json={
            "name": "MĒDU", "kind": "script", "text": "MĒDU: all your music, everywhere.",
            "seconds": 10})
        await app.state.breaks.settle()
        ads = {a["name"]: a for a in (await client.get("/backend/v1/admin/fm/ads",
                                                       headers=ADMIN)).json()["ads"]}
        assert world.searches == ["best biryani Koramangala"]
        assert ads["Spice Garden"]["status"] == "ready"
        assert ads["Spice Garden"]["sources"] == ["https://spice.example"]
        assert any("Koramangala 5th block" in c["messages"][1]["content"]
                   for c in world.chats)
        assert ads["MĒDU"]["script"] == "MĒDU: all your music, everywhere."
        assert written.json()["id"] in ads["MĒDU"]["id"]
        station = await make(client, source="playlist", playlist_id="p1",
                             ads={"enabled": True, "every": 2, "per_break": 2,
                                  "ids": [made.json()["id"], written.json()["id"]]},
                             rj={"enabled": True, "every": 3, "seconds": 10,
                                 "kinds": ["station_id"]})
        rundown = (await client.get(f"/backend/v1/admin/fm/{station['id']}/rundown",
                                    headers=ADMIN)).json()
        entries = rundown["entries"]
        # Planned an hour ahead, every entry starting where the one before it ends.
        assert entries[-1]["start"] + entries[-1]["seconds"] * 1000 - clock[0] * 1000 >= 3.6e6
        for a, b in zip(entries, entries[1:]):
            assert abs(a["start"] + a["seconds"] * 1000 - b["start"]) < 2
        types = [e["type"] for e in entries]
        assert "ad" in types and "link" in types and "song" in types
        first_ads = [e for e in entries if e["type"] == "ad"][:2]
        assert {e["title"] for e in first_ads} == {"Spice Garden", "MĒDU"}
        assert all(e["label"] == "Station ID" for e in entries if e["type"] == "link")
        # No more than two songs back to back before an ad break.
        run = 0
        for entry in entries:
            run = run + 1 if entry["type"] == "song" else 0
            assert run <= 3
        # The ad plays at its real length from the gateway.
        ad = first_ads[0]
        audio = await client.get(f"/Audio/{ad['id']}/stream?static=true")
        assert audio.status_code == 200
        assert abs(await app.state.ai.audio_length(audio.content) - ad["seconds"]) < 0.15
        # Changing the station plans its breaks again; no break is left behind.
        await client.put(f"/backend/v1/admin/fm/{station['id']}", headers=ADMIN, json={
            "name": "Night FM", "source": "playlist", "playlist_id": "p1"})
        later = (await client.get(f"/backend/v1/admin/fm/{station['id']}/rundown",
                                  headers=ADMIN)).json()["entries"]
        assert all(e["type"] == "song" for e in later[1:])


async def test_links_are_only_made_for_listeners_and_soon(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1",
                             rj={"enabled": True, "every": 1, "seconds": 10})
        before = len(world.prompts)
        rundown = (await client.get(f"/backend/v1/admin/fm/{station['id']}/rundown",
                                    headers=ADMIN)).json()["entries"]
        await app.state.fm.settle()
        assert len(world.prompts) == before  # the dashboard looking makes nothing
        assert sum(e["type"] == "link" for e in rundown) > 5
        # Nor does listing the stations (an app's FM page): nobody is tuned in.
        await client.get("/backend/v1/fm")
        await app.state.fm.settle()
        assert len(world.prompts) == before
        await client.get(f"/backend/v1/fm/{station['id']}")
        await app.state.fm.settle()
        made = len(world.prompts) - before
        soon = sum(1 for e in rundown if e["type"] == "link"
                   and e["start"] / 1000 < clock[0] + 20 * 60)
        assert made == soon and 0 < made < sum(e["type"] == "link" for e in rundown)


async def test_a_station_of_songs_that_sound_like_a_playlist(tmp_path, monkeypatch):
    from medu_server import fm
    monkeypatch.setattr(fm, "MIN_SONGS", 1)
    async with studio(tmp_path) as (world, app, client):
        station = await make(client, sources=[{"type": "like", "of": "playlist",
                                               "ids": ["p2"], "size": 10}])
        settings = (await client.get("/backend/v1/admin/fm", headers=ADMIN)).json()
        source = settings["stations"][0]["sources"][0]
        assert source["type"] == "like" and source["of"] == "playlist"
        assert source["picks"] == [{"id": "p2", "name": "P2"}]
        # AudioMuse was asked for songs like the playlist's own (three, seed).
        asked = {r.url.path for r in world.provider_calls if "similar" in r.url.path}
        assert asked
        heard = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        ids = {e["item"]["Id"] for e in [heard["now"], *heard["next"]]}
        assert ids and not ids & {"three", "seed"}  # not the playlist's own songs
        mixed = await make(client, sources=[{"type": "like", "of": "playlist", "ids": ["p2"],
                                             "size": 10, "include": True}])
        assert mixed["songs"] > station["songs"]


async def test_prompts_steer_ads_and_links_with_navigator_on_the_web(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        voice = await set_up(client)
        await client.put("/backend/v1/admin/fm/ai", headers=ADMIN, json={"search": {
            "provider": "navigator", "url": "http://nav.test", "key": "nvg_test"}})
        settings = (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()
        assert settings["search"]["key_set"] and "nvg_test" not in json.dumps(settings)
        world.say = None
        made = await client.post("/backend/v1/admin/fm/ads", headers=ADMIN, json={
            "name": "Tech roast", "prompt": "A very funny parody ad roasting today's top tech "
            "news.", "web": True, "seconds": 20, "voice_id": voice["id"]})
        assert made.status_code == 201, made.text
        await app.state.breaks.settle()
        ad = (await client.get("/backend/v1/admin/fm/ads", headers=ADMIN)).json()["ads"][0]
        assert ad["status"] == "ready", ad
        assert ad["sources"] == ["https://news.example/robots"]
        # The language model wrote the search, then the ad from what Navigator found.
        assert world.searches and "roasting" in world.chats[-2]["messages"][1]["content"]
        assert "Robot vacuums" in world.chats[-1]["messages"][1]["content"]
        assert "very funny parody" in world.chats[-1]["messages"][1]["content"]
        station = await make(client, source="playlist", playlist_id="p1", rj={
            "enabled": True, "every": 1, "seconds": 10, "kinds": ["news"],
            "prompt": "Roast the day's weirdest tech headline, then play the hits."})
        sample = await client.post(f"/backend/v1/admin/fm/{station['id']}/sample",
                                   headers=ADMIN, json={"kind": "news"})
        assert sample.status_code == 200, sample.text
        link_chat = world.chats[-1]["messages"]
        assert "Roast the day's weirdest tech headline" in link_chat[0]["content"]
        assert "Robot vacuums" in link_chat[1]["content"]


async def test_shouting_or_unpunctuated_text_is_tidied_before_it_is_spoken(tmp_path):
    from medu_server.rj import sentence_case, spoken, untidy
    assert untidy("SNOOZE BUTTON PRO IS HERE THE ALARM CLOCK THAT NEGOTIATES WITH YOU")
    assert untidy("MĒDU Is The Music App That Is Advertising Itself Right Now Today")
    assert untidy(" ".join(["word"] * 30))
    assert not untidy("Good morning, Hit Squad! That was Adele. Coming up: Coldplay.")
    assert sentence_case("HELLO THERE. I AM ZARA") == "Hello there. I am zara"
    assert spoken("Call Left Sock Rescue today. (sigh)") == "Call Left Sock Rescue today."
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        world.say = "Good morning, Hit Squad! Snooze Button Pro is here."
        fixed = await app.state.ai.tidy("GOOD MORNING HIT SQUAD SNOOZE BUTTON PRO IS HERE")
        assert fixed == "Good morning, Hit Squad! Snooze Button Pro is here."
        world.llm_down = True  # no model: still not shouting, and names keep their capitals
        fixed = await app.state.ai.tidy("GOOD MORNING HIT SQUAD. ZARA HERE", ["Zara"])
        assert fixed == "Good morning hit squad. Zara here"


async def test_a_stations_own_ads_in_its_style_with_fresh_takes_from_web_keywords(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        await set_up(client)
        await client.put("/backend/v1/admin/fm/ai", headers=ADMIN, json={"search": {
            "provider": "navigator", "url": "http://nav.test", "key": "nvg_test"}})
        station = await make(client, source="playlist", playlist_id="p1", name="Hit Squad",
                             rj={"enabled": False, "prompt": "Cheeky, terrible puns."},
                             ads={"enabled": True, "every": 1, "per_break": 1,
                                  "style": "Over-the-top infomercials."})
        other = await make(client, source="playlist", playlist_id="p1", name="Calm FM",
                           ads={"enabled": True, "every": 1, "per_break": 1})
        made = await client.post(f"/backend/v1/admin/fm/{station['id']}/ads", headers=ADMIN,
                                 json={"name": "Tech roast", "spot": "news", "web": True,
                                       "prompt": "Roast the latest tech headline.",
                                       "keywords": ["robot news", "gadget fails"],
                                       "every_hours": 3, "keep": 2, "seconds": 15})
        assert made.status_code == 201, made.text
        await app.state.breaks.settle()
        system = world.chats[-1]["messages"][0]["content"]
        # In the station's style: its name, show prompt and how its ads sound.
        assert "Hit Squad" in system and "terrible puns" in system
        assert "Over-the-top infomercials" in system and "news item" in system
        assert world.searches[-1] == "robot news"
        # Every three hours a new take, from the next keyword; the newest two are kept.
        for hours in (3, 6):
            clock[0] += 3 * 3600 + 1
            await client.get(f"/backend/v1/fm/{station['id']}")
            await app.state.breaks.settle()
        assert world.searches[-2:] == ["gadget fails", "robot news"]
        ads = (await client.get(f"/backend/v1/admin/fm/{station['id']}/ads",
                                headers=ADMIN)).json()["ads"]
        assert len(ads) == 1 and len(ads[0]["takes"]) == 2
        assert [t["keyword"] for t in ads[0]["takes"]] == ["robot news", "gadget fails"]
        audio = await client.get(f"/backend/v1/admin/fm/{station['id']}/ads/{ads[0]['id']}"
                                 "/audio?take=1", headers=ADMIN)
        assert audio.status_code == 200
        # It airs on its own station, as news, and not on the other one.
        mine = (await client.get(f"/backend/v1/admin/fm/{station['id']}/rundown",
                                 headers=ADMIN)).json()["entries"]
        theirs = (await client.get(f"/backend/v1/admin/fm/{other['id']}/rundown",
                                   headers=ADMIN)).json()["entries"]
        assert any(e["type"] == "ad" for e in mine)
        assert not any(e["type"] == "ad" for e in theirs)
        heard = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        spots = [e["item"] for e in [heard["now"], *heard["next"]] if e["item"].get("MeduFm")]
        assert spots and spots[0]["Artists"] == ["News · Hit Squad"]
        # Another station can't touch it; deleting the station deletes its ads.
        assert (await client.delete(f"/backend/v1/admin/fm/{other['id']}/ads/{ads[0]['id']}",
                                    headers=ADMIN)).status_code == 404
        await client.delete(f"/backend/v1/admin/fm/{station['id']}", headers=ADMIN)
        assert app.state.breaks._ads(station_id=station["id"]) == []


async def test_an_ad_cut_off_by_a_restart_is_made_later(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1")
        breaks = app.state.breaks
        made = await client.post(f"/backend/v1/admin/fm/{station['id']}/ads", headers=ADMIN,
                                 json={"name": "Snooze", "prompt": "A silly ad.", "seconds": 15})
        for task in list(breaks.tasks.values()):
            task.cancel()  # as if the server stopped
        await asyncio.gather(*breaks.tasks.values(), return_exceptions=True)
        breaks.tasks.clear()
        assert breaks._ad(made.json()["id"])["state"]["status"] == "new"
        ads = (await client.get(f"/backend/v1/admin/fm/{station['id']}/ads",
                                headers=ADMIN)).json()["ads"]
        assert ads[0]["making"]
        await breaks.settle()
        assert breaks.ad_out(breaks._ad(made.json()["id"]))["status"] == "ready"


async def test_hosts_banter_over_the_stations_music_with_jingles(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        clock = [1_000_000.0]
        app.state.fm.clock = lambda: clock[0]
        lead = await set_up(client)
        cast = (await client.get("/backend/v1/admin/fm/voices/cast", headers=ADMIN)).json()
        assert {c["key"] for c in cast["cast"]} >= {"zara", "max", "dev", "luna"}
        made = await client.post("/backend/v1/admin/fm/voices/cast/max", headers=ADMIN)
        assert made.status_code == 201, made.text
        design = world.prompts[-1]["1"]["inputs"]
        assert "hype man" in design["instruct"] and "Turn it up" in design["text"]
        max_voice = made.json()
        # Made again, it is the same voice, not a second one.
        again = await client.post("/backend/v1/admin/fm/voices/cast/max", headers=ADMIN)
        assert again.json()["id"] == max_voice["id"]
        station = await make(client, source="playlist", playlist_id="p1", name="Hit Squad",
                             frequency="95.5",
                             rj={"enabled": True, "name": "Zara", "voice_id": lead["id"],
                                 "every": 1, "seconds": 20, "kinds": ["station_id"],
                                 "cohosts": [{"name": "Max", "voice_id": max_voice["id"],
                                              "persona": "the cheeky hype man"}]})
        # The station's music: one ComfyUI job for all of it, the GPU freed around it.
        frees = world.frees
        music = await client.post(f"/backend/v1/admin/fm/{station['id']}/music",
                                  headers=ADMIN)
        assert music.status_code == 202
        await app.state.breaks.settle()
        job = next(g for g in world.prompts if any(
            n["class_type"] == "EmptyAceStep1.5LatentAudio" for n in g.values()))
        assert sum(n["class_type"] == "SaveAudio" for n in job.values()) == 3
        assert world.frees >= frees + 2
        state = (await client.get(f"/backend/v1/admin/fm/{station['id']}/music",
                                  headers=ADMIN)).json()
        assert state["status"] == "ready" and len(state["beds"]) == 1
        assert [j["text"] for j in state["jingles"]][0] == "Ninety-five point five! Hit Squad!"
        bed = state["beds"][0].rsplit("/", 1)[1]
        played = await client.get(f"/backend/v1/admin/fm/{station['id']}/music/{bed}",
                                  headers=ADMIN)
        assert played.status_code == 200
        # A link: the hosts talk to each other, over the bed. Each line is cloned from its
        # host's own reference with that host's own seed, all in one ComfyUI job, so a host
        # sounds like the same person on every line.
        world.say = ("Zara: You're locked in to the Hit Squad, oh my gosh!\n"
                     "Max: Ha! She says that every time.\nZara: Because it's true!")
        heard = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        await app.state.breaks.settle()
        system = world.chats[-1]["messages"][0]["content"]
        assert "Max: the cheeky hype man" in system and "'Name: words'" in system
        talk = next(g for g in reversed(world.prompts) if sum(
            n["class_type"] == "FB_Qwen3TTSVoiceClone" for n in g.values()) > 1)
        clones = [talk[k]["inputs"] for k in sorted(talk)
                  if talk[k]["class_type"] == "FB_Qwen3TTSVoiceClone"]
        assert [c["target_text"][:4] for c in clones] == ["You'", "Ha! ", "Beca"]
        assert not any(n["class_type"] == "FB_Qwen3TTSDialogueInference"
                       for n in talk.values())
        loads = [c["ref_audio"][0] for c in clones]  # the host's own reference clip
        assert loads[0] == loads[2] != loads[1]
        zara, max_line, zara_again = clones
        assert zara["seed"] == zara_again["seed"] != max_line["seed"]
        assert zara["ref_text"] == zara_again["ref_text"] and zara["ref_text"]
        sampling = ("temperature", "top_p", "top_k", "repetition_penalty")
        assert all(c[k] == zara[k] for c in clones for k in sampling)
        assert sum(n["class_type"] == "SaveAudio" for n in talk.values()) == 3
        # Zara on her own (a jingle) speaks with that same seed.
        alone = [g["2"]["inputs"] for g in world.prompts
                 if g.get("2", {}).get("class_type") == "FB_Qwen3TTSVoiceClone"]
        assert alone and all(a["seed"] == zara["seed"] for a in alone
                             if a["ref_text"] == zara["ref_text"])
        link = next(e["item"] for e in [heard["now"], *heard["next"]]
                    if e["item"].get("MeduFm", {}).get("break") == "link")
        audio = await client.get(f"/Audio/{link['Id']}/universal")
        assert audio.status_code == 200
        path = tmp_path / "link.mp3"
        path.write_bytes(audio.content)
        from medu_server.rj import decode, length_of
        assert abs(length_of(decode("ffmpeg", audio.content)) - 20) < 0.3


async def test_hosts_lines_fall_back_to_one_dialogue_take_if_cloning_fails(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        other = (await client.post("/backend/v1/admin/fm/voices/cast/max",
                                   headers=ADMIN)).json()
        ai = app.state.ai
        voices = {"Zara": ai.voice(lead["id"]), "Max": ai.voice(other["id"])}
        lines = [("Zara", "Hello there, night owls."), ("Max", "Ha! Hello."),
                 ("Zara", "Stay with us.")]
        from medu_server.rj import length_of
        pcm = await ai.dialogue(voices, lines)
        both = world.prompts[-1]
        assert sum(n["class_type"] == "FB_Qwen3TTSVoiceClone" for n in both.values()) == 3
        assert length_of(pcm) > 3  # three lines and the pauses between them
        world.refuse = lambda graph: sum(n["class_type"] == "FB_Qwen3TTSVoiceClone"
                                         for n in graph.values()) > 1
        pcm = await ai.dialogue(voices, lines)
        take = world.prompts[-1]
        assert any(n["class_type"] == "FB_Qwen3TTSDialogueInference" for n in take.values())
        assert length_of(pcm) > 1


def test_frequencies_are_said_like_a_host_says_them():
    from medu_server.breaks import spoken_frequency
    assert spoken_frequency("95.5") == "Ninety-five point five"
    assert spoken_frequency("104.0") == "One oh four point oh"
    assert spoken_frequency("88") == "Eighty-eight"
    assert spoken_frequency("Radio") == "Radio"


async def test_a_link_not_ready_plays_the_stations_music_and_is_made_again(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1", name="Hit Squad",
                             frequency="95.5", rj={"enabled": True, "seconds": 20})
        breaks = app.state.breaks
        await client.post(f"/backend/v1/admin/fm/{station['id']}/music", headers=ADMIN)
        await breaks.settle()
        with app.state.catalogue.db() as db:
            db.execute("INSERT INTO fm_breaks (id, station_id, kind, start, seconds, data, "
                       "status) VALUES ('f' || hex(randomblob(15)), ?, 'link', ?, 20, '{}', "
                       "'failed')", (station["id"], breaks.clock()))
            failed = db.execute("SELECT id FROM fm_breaks WHERE status='failed'").fetchone()[0]
        path = await breaks.audio(failed)
        # Not silence: the station's jingle and bed, exactly as long as the slot.
        assert path.parent.name == "filler"
        from medu_server.rj import decode, length_of
        pcm = decode("ffmpeg", path.read_bytes())
        assert abs(length_of(pcm) - 20) < 0.3 and max(pcm[44100 * 4:44100 * 8]) > 0
        # A link being made when the server stopped is made again after it starts.
        with app.state.catalogue.db() as db:
            db.execute("UPDATE fm_breaks SET status='making' WHERE id=?", (failed,))
        from medu_server.breaks import Breaks
        Breaks(app.state.catalogue, breaks.jellyfin, app.state.ai)
        with app.state.catalogue.db() as db:
            assert db.execute("SELECT status FROM fm_breaks WHERE id=?",
                              (failed,)).fetchone()[0] == "planned"


async def test_links_play_over_tracks_of_the_bed_library(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        breaks = app.state.breaks
        folder = breaks.audio_dir / "beds" / "upbeat"
        folder.mkdir(parents=True)
        for name in ("one.wav", "two.wav"):
            (folder / name).write_bytes(tone(120))
        beds = (await client.get("/backend/v1/admin/fm/beds", headers=ADMIN)).json()
        assert [t["name"] for t in beds["moods"]["upbeat"]] == ["one.wav", "two.wav"]
        assert beds["moods"]["upbeat"][0]["seconds"] == 120
        station = await make(client, source="playlist", playlist_id="p1", name="Hit Squad",
                             frequency="95.5",
                             rj={"enabled": True, "voice_id": lead["id"], "seconds": 20,
                                 "style": "morning", "kinds": ["station_id"]})
        data = app.state.fm._row(station["id"])["data"]
        bed, at, sting = breaks.music_for(json.loads(data), "link", station["id"])
        assert bed.parent == folder and 18 <= at <= 66 and sting is None
        # Its jingles: no music model, just the start of library tracks and the voice.
        await client.post(f"/backend/v1/admin/fm/{station['id']}/music", headers=ADMIN)
        await breaks.settle()
        state = breaks.music(station["id"])
        assert state["status"] == "ready" and state["beds"] == [] and len(state["jingles"]) == 3
        assert not any(n["class_type"].startswith("EmptyAceStep")
                       for g in world.prompts for n in g.values())
        # A station that asks for generated music doesn't use the library.
        data = json.loads(data)
        data["rj"]["bed_mood"] = "generated"
        assert breaks.library_bed(data) is None


def test_titles_lose_their_artist_and_refusals_never_air():
    from medu_server.breaks import fallback_link
    from medu_server.rj import refusal, title_of
    song = {"Name": "Jordin Sparks - Tattoo", "Artists": ["Jordin Sparks"]}
    assert title_of(song) == "Tattoo"
    assert title_of({"Name": "Pitbull - Feel This Moment (Official Video)",
                     "Artists": ["Pitbull"]}) == "Feel This Moment"
    assert title_of({"Name": "Up - Down", "Artists": ["Someone"]}) == "Up - Down"
    assert "That was Tattoo, by Jordin Sparks!" in fallback_link({"name": "Hits"}, [song], None)
    assert refusal("I cannot write a pop music news item because the provided web results "
                   "contain only financial information.")
    assert not refusal("Oh my gosh, I can not wait for this one!")


async def test_the_studio_runs_a_station_by_hand_and_listeners_follow(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1", name="Hit Squad",
                             frequency="95.5",
                             rj={"enabled": True, "voice_id": lead["id"], "seconds": 20,
                                 "kinds": ["link"], "every": 2})
        sid = station["id"]
        ad = (await client.post(f"/backend/v1/admin/fm/{sid}/ads", headers=ADMIN, json={
            "name": "Spice Garden", "kind": "script", "seconds": 10,
            "text": "Spice Garden, the best biryani in town. Open late."})).json()
        await app.state.breaks.settle()
        # A device tuned in.
        memory = app.state.devices.recall("alice", "phone")
        memory["fm"] = {"id": sid, "name": "Hit Squad", "frequency": "95.5"}

        async def act(**body):
            response = await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN,
                                         json=body)
            assert response.status_code == 200, response.text
            return response.json()

        def back_to_back(entries):
            return all(abs(a["start"] + a["seconds"] * 1000 - b["start"]) < 5
                       for a, b in zip(entries, entries[1:]))

        before = (await client.get(f"/backend/v1/admin/fm/{sid}/rundown",
                                   headers=ADMIN)).json()
        assert before["listeners"] == 1
        assert before["lock_seconds"] == 60
        song = before["entries"][0]
        left = (song["start"] + song["seconds"] * 1000 - before["server_time"]) / 1000
        assert left > 90  # the song on air goes on past the minute
        # An ad next: right after the song on air, everything after it later.
        after = await act(action="play", what="ad", ref=ad["id"])
        entries = after["entries"]
        assert entries[0]["id"] == song["id"] and entries[0]["locked"]
        assert entries[1]["type"] == "ad" and entries[1]["title"] == "Spice Garden"
        assert not entries[1]["locked"]
        assert entries[2]["id"] == before["entries"][1]["id"] and back_to_back(entries)
        assert memory["tune"]["station_id"] == sid  # the listener is told to read it again
        first = memory["tune"]["request"]
        # Nothing changes at once: "now" is refused, and skip ends the song a minute on.
        refused = await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN, json={
            "action": "play", "what": "ad", "ref": ad["id"], "when": "now"})
        assert refused.status_code == 422
        after = await act(action="skip")
        assert after["entries"][1]["type"] == "ad"
        assert 58000 < after["entries"][1]["start"] - after["server_time"] < 60500
        assert memory["tune"]["request"] != first
        # Within the minute the ad is settled: it can't be removed or moved, and what is
        # put on next goes after it.
        app.state.fm.clock = lambda real=app.state.fm.clock: real() + 10
        settled = after["entries"][1]
        for change in ({"action": "remove"}, {"action": "move", "by": 1}, ):
            held = await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN, json={
                **change, "item": settled["id"], "start": settled["start"]})
            assert held.status_code == 409, held.text
        assert (await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN,
                                  json={"action": "skip"})).status_code == 409
        # Words for the hosts, next: spoken as given, after what is settled.
        after = await act(action="play", what="say", text="Big news, Hit Squad! Free biryani.")
        entries = after["entries"]
        assert entries[1]["id"] == settled["id"] and entries[1]["locked"]
        free = next(n for n, e in enumerate(entries) if not e["locked"])  # past the minute
        assert entries[free]["type"] == "link" and back_to_back(entries)
        await app.state.breaks.settle()
        after = (await client.get(f"/backend/v1/admin/fm/{sid}/rundown", headers=ADMIN)).json()
        assert after["entries"][free]["status"] == "ready"
        assert after["entries"][free]["text"] == "Big news, Hit Squad! Free biryani."
        # A song next; then it is moved down and removed.
        after = await act(action="play", what="song", ref="seed")
        assert after["entries"][free]["id"] == "seed"
        later = after["entries"][free + 2]
        moved = await act(action="move", item=later["id"], start=later["start"], by=1)
        assert moved["entries"][free + 3]["id"] == later["id"] and back_to_back(moved["entries"])
        gone = await act(action="remove", item=later["id"],
                         start=moved["entries"][free + 3]["start"])
        assert back_to_back(gone["entries"])
        assert gone["entries"][free + 3]["id"] != later["id"]
        # What can't be done says so.
        bad = await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN,
                                json={"action": "remove", "item": "nope"})
        assert bad.status_code == 404
        assert (await client.post(f"/backend/v1/admin/fm/{sid}/studio",
                                  json={"action": "skip"})).status_code == 403


async def test_music_is_brought_into_the_bed_library_from_jellyfin(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        handle = world.handle

        async def with_audio(request):
            if request.url.path.startswith("/Audio/") and request.url.path.endswith("/stream"):
                return httpx.Response(200, content=tone(3))
            return await handle(request)
        world.handle = with_audio
        app.state.jellyfin.client._transport = httpx.MockTransport(with_audio)
        started = await client.post("/backend/v1/admin/fm/beds/import", headers=ADMIN, json={
            "mood": "Lounge", "type": "playlist", "ids": ["p1"]})
        assert started.status_code == 202, started.text
        await app.state.beds.task
        beds = (await client.get("/backend/v1/admin/fm/beds", headers=ADMIN)).json()
        assert beds["job"]["added"] == 3 and not beds["job"]["running"]
        tracks = beds["moods"]["lounge"]
        assert len(tracks) == 3 and all(t["name"].endswith(".mp3") for t in tracks)
        assert 2.5 < tracks[0]["seconds"] < 3.5
        name = tracks[0]["name"]
        heard = await client.get(f"/backend/v1/admin/fm/beds/lounge/{name}", headers=ADMIN)
        assert heard.status_code == 200 and heard.headers["content-type"] == "audio/mpeg"
        # An upload, a move to another mood, and removal.
        up = await client.post("/backend/v1/admin/fm/beds/lounge?name=My%20Theme.wav",
                               headers=ADMIN, content=tone(2))
        assert up.status_code == 201 and len(up.json()["moods"]["lounge"]) == 4
        assert (await client.put(f"/backend/v1/admin/fm/beds/lounge/{name}", headers=ADMIN,
                                 json={"to": "party"})).status_code == 204
        assert (await client.delete("/backend/v1/admin/fm/beds/lounge/My Theme.mp3",
                                    headers=ADMIN)).status_code == 204
        beds = (await client.get("/backend/v1/admin/fm/beds", headers=ADMIN)).json()
        assert len(beds["moods"]["lounge"]) == 2 and len(beds["moods"]["party"]) == 1
        assert (await client.delete("/backend/v1/admin/fm/beds/party",
                                    headers=ADMIN)).status_code == 204
        assert (await client.get("/backend/v1/admin/fm/beds/lounge/..%2Fx.mp3",
                                 headers=ADMIN)).status_code in (404, 422)
        assert (await client.get("/backend/v1/admin/fm/beds")).status_code == 403


async def test_a_spot_being_made_says_what_it_is_doing(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1", name="Hits")
        gate, handle = asyncio.Event(), world.handle

        async def slow(request):
            if request.url.host == "comfy.test" and request.url.path == "/prompt":
                await gate.wait()
            return await handle(request)
        app.state.ai.http._transport = httpx.MockTransport(slow)
        made = await client.post(f"/backend/v1/admin/fm/{station['id']}/ads", headers=ADMIN,
                                 json={"name": "News", "kind": "ai", "spot": "news",
                                       "prompt": "Today's news", "seconds": 10})
        assert made.status_code == 201, made.text
        for _ in range(200):
            await asyncio.sleep(0.01)
            ad = (await client.get(f"/backend/v1/admin/fm/{station['id']}/ads",
                                   headers=ADMIN)).json()["ads"][0]
            if ad["progress"] and ad["progress"]["stage"] == "Speaking it":
                break
        assert ad["making"] and ad["spot"] == "news"
        assert ad["progress"]["now"] >= ad["progress"]["started"]
        gate.set()
        await app.state.breaks.settle()
        ad = (await client.get(f"/backend/v1/admin/fm/{station['id']}/ads",
                               headers=ADMIN)).json()["ads"][0]
        assert ad["status"] == "ready" and ad["progress"] is None


async def test_something_is_played_over_what_is_on_air_and_the_schedule_stays(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1", name="Hit Squad",
                             rj={"enabled": True, "voice_id": lead["id"], "kinds": ["link"],
                                 "every": 6})
        sid = station["id"]
        memory = app.state.devices.recall("alice", "phone")
        memory["fm"] = {"id": sid, "name": "Hit Squad", "frequency": ""}
        before = (await client.get(f"/backend/v1/admin/fm/{sid}/rundown", headers=ADMIN)).json()
        assert before["over"] == []
        said = await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN, json={
            "action": "over", "what": "say", "text": "Big news, Hit Squad!", "duck": 20})
        assert said.status_code == 200, said.text
        after = said.json()
        # The schedule is as it was: the words are a thing on top of it.
        plan = [(e["id"], e["start"], e["seconds"]) for e in before["entries"]]
        assert [(e["id"], e["start"], e["seconds"]) for e in after["entries"]][:len(plan)] == plan
        over, = after["over"]
        assert over["duck"] == 0.2 and over["name"] == "Announcement" and over["seconds"] > 1
        assert 4000 < over["start"] - after["server_time"] < 5500  # time to load it
        assert memory["tune"]["station_id"] == sid  # the devices tuned in are told
        # A listener's app is given it, and its audio like any item's.
        listener = (await client.get(f"/backend/v1/fm/{sid}")).json()
        assert listener["over"] == [{k: over[k] for k in ("id", "start", "seconds", "duck",
                                                          "name")}]
        assert listener["now"]["item"]["Id"] == before["entries"][0]["id"]
        heard = await client.get(f"/Audio/{over['id']}/universal")
        assert heard.status_code == 200 and heard.headers["content-type"] == "audio/mpeg"
        # One thing at a time; and when it is over, it is gone from what the apps are told.
        again = await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN, json={
            "action": "over", "what": "say", "text": "Again!"})
        assert again.status_code == 409, again.text
        app.state.fm.clock = lambda real=app.state.fm.clock: real() + 60
        assert (await client.get(f"/backend/v1/fm/{sid}")).json()["over"] == []
        # The server's clock, for devices to set theirs by.
        clock = (await client.get("/backend/v1/time")).json()
        assert abs(clock["time"] - app.state.fm.clock() * 1000) < 1000


async def test_two_stations_cannot_share_a_frequency(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        one = await make(client, source="playlist", playlist_id="p1", name="One",
                         frequency="95.5")
        body = {"name": "Two", "frequency": "95.50", "source": "playlist", "playlist_id": "p1"}
        clash = await client.post("/backend/v1/admin/fm", headers=ADMIN, json=body)
        assert clash.status_code == 409 and "One" in clash.json()["detail"]
        two = await client.post("/backend/v1/admin/fm", headers=ADMIN,
                                json={**body, "frequency": "98.3"})
        assert two.status_code in (200, 201), two.text
        moved = await client.put(f"/backend/v1/admin/fm/{two.json()['id']}", headers=ADMIN,
                                 json={**body, "frequency": "95.5"})
        assert moved.status_code == 409
        # Its own frequency is no clash, and stations without one are fine together.
        same = await client.put(f"/backend/v1/admin/fm/{one['id']}", headers=ADMIN, json={
            **body, "name": "One again", "frequency": "95.5"})
        assert same.status_code == 200, same.text


async def test_every_request_to_the_ai_services_is_kept_in_a_history(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1",
                             rj={"enabled": True, "every": 1, "seconds": 10})
        await client.get(f"/backend/v1/fm/{station['id']}")
        await app.state.fm.settle()
        history = (await client.get("/backend/v1/admin/fm/ai/requests", headers=ADMIN)).json()
        rows = history["requests"]
        comfy = [r for r in rows if r["service"] == "ComfyUI"]
        assert {"Start a job", "Job finished", "Fetch the audio"} <= {r["action"] for r in comfy}
        # Asking whether a job is done, every second, is not a row of its own.
        assert not any("history" in r["target"] and r["action"].startswith("GET") for r in rows)
        assert all(r["ms"] >= 0 and r["at"] > 0 for r in rows)
        assert rows == sorted(rows, key=lambda r: -r["id"])
        counted = {s["service"]: s["requests"] for s in history["services"]}
        assert counted["ComfyUI"] == len(comfy)
        only = (await client.get("/backend/v1/admin/fm/ai/requests?service=ComfyUI&limit=2",
                                 headers=ADMIN)).json()["requests"]
        assert len(only) == 2 and all(r["service"] == "ComfyUI" for r in only)
        cleared = await client.delete("/backend/v1/admin/fm/ai/requests", headers=ADMIN)
        assert cleared.status_code == 204
        after = (await client.get("/backend/v1/admin/fm/ai/requests", headers=ADMIN)).json()
        assert after["requests"] == []


async def test_an_rj_is_made_on_its_own_heard_and_kept_for_stations_to_pick(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        voice = (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()["voices"][0]
        who = {"name": "RJ Zara", "voice_id": voice["id"], "persona": "Dry, quick, kind",
               "style": "late_night", "language": "English"}
        # Heard before anything is saved: her own words, or the ones typed.
        heard = await client.post("/backend/v1/admin/fm/rjs/hear", headers=ADMIN,
                                  json={**who, "text": "Good evening, night owls."})
        assert heard.status_code == 200 and heard.headers["content-type"] == "audio/mpeg"
        assert "Good%20evening" in heard.headers["x-line"] and len(heard.content) > 500
        own = await client.post("/backend/v1/admin/fm/rjs/hear", headers=ADMIN, json=who)
        assert own.status_code == 200 and own.headers["x-line"]
        assert (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()["rjs"] == []
        made = await client.post("/backend/v1/admin/fm/rjs", headers=ADMIN, json=who)
        assert made.status_code == 201
        rj = made.json()
        changed = await client.put(f"/backend/v1/admin/fm/rjs/{rj['id']}", headers=ADMIN,
                                   json={**who, "persona": "Warm and slow"})
        assert changed.status_code == 200, changed.text
        assert changed.json()["persona"] == "Warm and slow" and changed.json()["id"] == rj["id"]
        listed = (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()["rjs"]
        assert [r["name"] for r in listed] == ["RJ Zara"]
        # A voice that doesn't exist, or a style there isn't, is refused.
        bad = await client.post("/backend/v1/admin/fm/rjs", headers=ADMIN,
                                json={**who, "voice_id": "0" * 32})
        assert bad.status_code == 422
        assert (await client.post("/backend/v1/admin/fm/rjs", headers=ADMIN,
                                  json={**who, "style": "shouty"})).status_code == 422
        gone = await client.delete(f"/backend/v1/admin/fm/rjs/{rj['id']}", headers=ADMIN)
        assert gone.status_code == 204
        assert (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()["rjs"] == []


async def test_a_voice_is_cloned_from_a_recording_and_kept_like_a_designed_take(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        before = len((await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()["voices"])
        short = await client.post("/backend/v1/admin/fm/voices/clone", headers=ADMIN,
                                  content=tone(1))
        assert short.status_code == 422   # too short to clone
        take = await client.post("/backend/v1/admin/fm/voices/clone?said=Hello%20there",
                                 headers=ADMIN, content=tone(8))
        assert take.status_code == 200, take.text
        take = take.json()
        assert take["ready"] and take["cloned"] and take["text"] == "Hello there"
        # A take isn't one of the voices until it is kept.
        listed = (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()["voices"]
        assert len(listed) == before
        kept = await client.post("/backend/v1/admin/fm/voices/keep", headers=ADMIN,
                                 json={"take": take["id"], "name": "My own voice"})
        assert kept.status_code == 200
        listed = (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()["voices"]
        assert len(listed) == before + 1 and "My own voice" in [v["name"] for v in listed]
        found = (await client.get("/backend/v1/admin/fm/ai/found", headers=ADMIN)).json()
        assert found["comfyui"]["error"] == "" and found["comfyui"]["engines"]


async def test_a_station_mixes_one_thing_into_the_next_as_it_is_set_to(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1", name="Smooth FM",
                             crossfade=4, talk_over=6, talk_under=40,
                             rj={"enabled": True, "voice_id": lead["id"], "seconds": 20,
                                 "kinds": ["link"], "every": 1})
        assert (station["crossfade"], station["talk_over"], station["talk_under"]) == (4, 6, 40)
        heard = (await client.get(f"/backend/v1/fm/{station['id']}")).json()
        plan = [heard["now"], *heard["next"]]
        assert all(abs(a["start"] + a["seconds"] * 1000 - b["start"]) < 5
                   for a, b in zip(plan, plan[1:]))  # slots are still back to back
        for before, item in zip(plan, plan[1:]):
            talk, was_talk = "MeduFm" in item["item"], "MeduFm" in before["item"]
            whole = before["item"]["RunTimeTicks"] / 10_000_000
            if was_talk:
                # The hosts' last 6 seconds are over the start of the song, kept low.
                assert not talk and item["fade"] == 6 and item["under"] == 0.4
                assert before["seconds"] == 14 and "cut_in" not in item
            else:
                # The song's last 4 seconds are under what follows: here, the hosts.
                assert talk and item["fade"] == 4 and item["cut_in"] is True
                assert abs(whole - before["seconds"] - 4) < 0.01 and "under" not in item
        assert "fade" not in heard["now"]
        # A station without it: nothing overlaps.
        plain = await make(client, source="playlist", playlist_id="p1", name="Plain")
        heard = (await client.get(f"/backend/v1/fm/{plain['id']}")).json()
        assert all("fade" not in e for e in [heard["now"], *heard["next"]])


async def test_takes_of_a_voice_are_kept_to_choose_between(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        made = []
        for n in range(3):
            take = await client.post("/backend/v1/admin/fm/voices/take", headers=ADMIN, json={
                "description": f"A warm radio voice, take number {n}", "engine": "qwen",
                "language": "English"})
            assert take.status_code == 201, take.text
            made.append(take.json()["id"])
        listed = (await client.get("/backend/v1/admin/fm/voices/takes", headers=ADMIN)).json()
        assert listed["kept"] == 30 and {t["id"] for t in listed["takes"]} == set(made)
        # Each voice has its own takes: one made while changing another voice isn't here.
        other = (await client.post("/backend/v1/admin/fm/voices/take", headers=ADMIN, json={
            "description": "A deep late night voice, slow and close", "engine": "qwen",
            "language": "English", "of": "ab" * 16})).json()
        listed = (await client.get("/backend/v1/admin/fm/voices/takes", headers=ADMIN)).json()
        assert other["id"] not in {t["id"] for t in listed["takes"]}
        theirs = (await client.get(f"/backend/v1/admin/fm/voices/takes?of={'ab' * 16}",
                                   headers=ADMIN)).json()
        assert [t["id"] for t in theirs["takes"]] == [other["id"]]
        # An earlier one is chosen and saved; the others are still there to go back to.
        kept = await client.post("/backend/v1/admin/fm/voices/keep", headers=ADMIN,
                                 json={"take": made[0], "name": "Dev"})
        assert kept.status_code == 200
        left = (await client.get("/backend/v1/admin/fm/voices/takes", headers=ADMIN)).json()
        assert {t["id"] for t in left["takes"]} == set(made[1:])
        assert (await client.get(f"/backend/v1/admin/fm/voices/{made[1]}/audio",
                                 headers=ADMIN)).status_code == 200
        # Saved over an existing voice, the take itself stays among the takes.
        over = await client.post("/backend/v1/admin/fm/voices/keep", headers=ADMIN,
                                 json={"take": made[1], "name": "Dev", "into": made[0]})
        assert over.status_code == 200 and over.json()["id"] == made[0]
        left = (await client.get("/backend/v1/admin/fm/voices/takes", headers=ADMIN)).json()
        assert {t["id"] for t in left["takes"]} == set(made[1:])
        gone = await client.delete(f"/backend/v1/admin/fm/voices/takes/{made[2]}", headers=ADMIN)
        assert gone.status_code == 204
        assert (await client.delete(f"/backend/v1/admin/fm/voices/takes/{made[0]}",
                                    headers=ADMIN)).status_code == 404  # a voice, not a take


async def test_the_default_voice_model_is_set_and_voices_are_moved_to_it(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        ai = (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()
        saved = await client.put("/backend/v1/admin/fm/ai", headers=ADMIN, json={
            "comfyui": {**{k: ai["comfyui"][k] for k in ("url", "keep_loaded")},
                        "engine": "chatterbox"}})
        assert saved.status_code == 200 and saved.json()["comfyui"]["engine"] == "chatterbox"
        assert app.state.ai.default_engine() == "chatterbox"
        moved = await client.post("/backend/v1/admin/fm/voices/engine", headers=ADMIN,
                                  json={"engine": "chatterbox"})
        assert moved.json()["changed"] >= 1
        voices = (await client.get("/backend/v1/admin/fm/ai", headers=ADMIN)).json()["voices"]
        assert next(v for v in voices if v["id"] == lead["id"])["engine"] == "chatterbox"
        # A ready-made RJ is a take first, and is that RJ once it is saved.
        take = (await client.post("/backend/v1/admin/fm/voices/take", headers=ADMIN, json={
            "description": "A bright morning show host, quick and warm", "engine": "chatterbox",
            "language": "English"})).json()
        cast = (await client.get("/backend/v1/admin/fm/voices/cast", headers=ADMIN)).json()["cast"]
        first = cast[0]
        assert first["text"] and first["voice_id"] is None
        kept = await client.post("/backend/v1/admin/fm/voices/keep", headers=ADMIN, json={
            "take": take["id"], "name": first["name"], "cast": first["key"]})
        assert kept.status_code == 200
        cast = (await client.get("/backend/v1/admin/fm/voices/cast", headers=ADMIN)).json()["cast"]
        assert cast[0]["voice_id"] == take["id"]


async def test_takes_of_an_ad_that_leave_the_air_are_kept_to_put_back(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1", name="Hit Squad")
        sid = station["id"]
        ad = (await client.post(f"/backend/v1/admin/fm/{sid}/ads", headers=ADMIN, json={
            "name": "Spice Garden", "kind": "script", "seconds": 10,
            "text": "Spice Garden, the best biryani in town. Open late."})).json()
        await app.state.breaks.settle()
        for _ in range(2):  # made again twice: one take on air, two kept from before
            await client.post(f"/backend/v1/admin/fm/{sid}/ads/{ad['id']}/make", headers=ADMIN)
            await app.state.breaks.settle()
        path = f"/backend/v1/admin/fm/{sid}/ads"
        ad = (await client.get(path, headers=ADMIN)).json()["ads"][0]
        assert len(ad["takes"]) == 1 and len(ad["history"]) == 2
        heard = await client.get(f"{path}/{ad['id']}/audio?take=1&old=true", headers=ADMIN)
        assert heard.status_code == 200
        # A kept take goes back on air, and the one it replaces is kept instead.
        oldest, on_air = ad["history"][-1], ad["takes"][0]
        back = await client.post(f"{path}/{ad['id']}/takes", headers=ADMIN, json={
            "action": "use", "made": oldest["made"], "old": True})
        assert back.status_code == 200, back.text
        ad = back.json()
        assert [t["made"] for t in ad["takes"]] == [oldest["made"]]
        assert on_air["made"] in [t["made"] for t in ad["history"]] and len(ad["history"]) == 2
        gone = await client.post(f"{path}/{ad['id']}/takes", headers=ADMIN, json={
            "action": "delete", "made": on_air["made"], "old": True})
        assert len(gone.json()["history"]) == 1
        only = await client.post(f"{path}/{ad['id']}/takes", headers=ADMIN, json={
            "action": "retire", "made": oldest["made"]})
        assert only.status_code == 409  # the last one on air stays


async def test_what_the_studio_has_said_is_kept_to_hear_and_air_again(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1", name="Hit Squad")
        sid = station["id"]  # no RJ of its own: a voice is picked to speak
        path = f"/backend/v1/admin/fm/{sid}/talks"
        made = await client.post(path, headers=ADMIN, json={
            "text": "Big news, Hit Squad!", "speaker": f"voice:{lead['id']}"})
        assert made.status_code == 201, made.text
        talk = made.json()
        assert talk["text"] == "Big news, Hit Squad!" and talk["seconds"] > 0.5
        assert talk["name"] == lead["name"]
        assert [t["id"] for t in (await client.get(path, headers=ADMIN)).json()["talks"]] \
            == [talk["id"]]
        assert (await client.get(f"{path}/{talk['id']}/audio", headers=ADMIN)).status_code == 200
        # Over the station, then on its schedule: the talk itself stays to use again.
        over = await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN, json={
            "action": "over", "what": "talk", "ref": talk["id"], "duck": 40})
        assert over.status_code == 200, over.text
        assert over.json()["over"][0]["duck"] == 0.4
        nxt = await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN, json={
            "action": "play", "what": "talk", "ref": talk["id"]})
        assert nxt.status_code == 200, nxt.text
        said = [e for e in nxt.json()["entries"] if e["type"] == "link"]
        assert said and said[0]["text"] == "Big news, Hit Squad!"
        assert len((await client.get(path, headers=ADMIN)).json()["talks"]) == 1
        assert (await client.delete(f"{path}/{talk['id']}", headers=ADMIN)).status_code == 204
        assert (await client.get(path, headers=ADMIN)).json()["talks"] == []


async def test_the_song_on_air_can_be_ended_in_a_few_seconds(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        await set_up(client)
        sid = (await make(client, source="playlist", playlist_id="p1"))["id"]
        skipped = await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN,
                                    json={"action": "skip", "after": 5})
        assert skipped.status_code == 200, skipped.text
        plan = skipped.json()
        assert 4000 < plan["entries"][1]["start"] - plan["server_time"] < 5500
        assert (await client.post(f"/backend/v1/admin/fm/{sid}/studio", headers=ADMIN,
                                  json={"action": "skip", "after": 2})).status_code == 422


async def test_a_jingle_is_made_from_words_a_voice_and_music_of_your_choice(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        sid = (await make(client, source="playlist", playlist_id="p1", name="Hit Squad"))["id"]
        path = f"/backend/v1/admin/fm/{sid}/music"
        made = await client.post(f"{path}/jingle", headers=ADMIN, json={
            "text": "Hit Squad! All day!", "voice_id": lead["id"], "music": "none"})
        assert made.status_code == 201, made.text
        jingles = made.json()["jingles"]
        assert [j["text"] for j in jingles] == ["Hit Squad! All day!"]
        assert jingles[0]["music"] == "No music" and jingles[0]["voice"] == lead["name"]
        name = jingles[0]["path"].split("/")[-1]
        assert (await client.get(f"{path}/{name}", headers=ADMIN)).status_code == 200
        # One more joins it; nothing is replaced.
        again = await client.post(f"{path}/jingle", headers=ADMIN, json={
            "text": "More music!", "music": "none"})
        assert len(again.json()["jingles"]) == 2
        # Music that isn't in the library is said, not swallowed.
        missing = await client.post(f"{path}/jingle", headers=ADMIN, json={
            "text": "More music!", "music": "track:upbeat/nothing.mp3"})
        assert missing.status_code == 409


async def test_each_kind_of_link_talks_into_the_song_as_it_is_set(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        station = await make(client, source="playlist", playlist_id="p1", rj={
            "enabled": True, "name": "Zara", "voice_id": lead["id"], "every": 1,
            "seconds": 20, "kinds": ["time_check"], "music": False,
            "mix": {"time_check": {"over": 6, "under": 50}, "joke": {"music": "none"}}})
        assert station["rj"]["mix"]["time_check"] == {"fade": None, "over": 6, "under": 50,
                                                      "music": ""}
        assert station["rj"]["mix"]["joke"]["music"] == "none"
        breaks = app.state.breaks
        assert breaks.music_for({"rj": station["rj"]}, "joke", station["id"])[0] is None
        plan = (await client.get(f"/backend/v1/admin/fm/{station['id']}/rundown",
                                 headers=ADMIN)).json()
        links = [e for e in plan["entries"] if e["type"] == "link"]
        assert links and all(e["seconds"] == 14 for e in links)  # 20 s, 6 of them over the song
        bad = await client.put(f"/backend/v1/admin/fm/{station['id']}", headers=ADMIN, json={
            **{k: station[k] for k in ("name", "frequency")}, "source": station["source"],
            "rj": {**station["rj"], "mix": {"time_check": {"over": 40}}}})
        assert bad.status_code == 422


async def test_the_song_before_a_link_fades_under_it_as_that_kind_is_set(tmp_path):
    async with studio(tmp_path) as (world, app, client):
        lead = await set_up(client)
        rj = {"enabled": True, "name": "Zara", "voice_id": lead["id"], "every": 2,
              "seconds": 20, "kinds": ["time_check"], "music": False}
        plain = await make(client, source="playlist", playlist_id="p1", rj=rj)
        faded = await make(client, source="playlist", playlist_id="p1", frequency="101.1",
                           talk_fade=5, rj=rj)
        assert faded["talk_fade"] == 5 and plain["talk_fade"] is None

        async def before_links(station):
            plan = (await client.get(f"/backend/v1/admin/fm/{station['id']}/rundown",
                                     headers=ADMIN)).json()
            entries = plan["entries"]
            return [a["seconds"] for a, b in zip(entries, entries[1:])
                    if b["type"] == "link" and a["start"] > plan["server_time"] + 61000], [
                    a["seconds"] for a, b in zip(entries, entries[1:])
                    if b["type"] != "link" and a["type"] == "song"]
        whole = set((await before_links(plain))[0]) | set((await before_links(plain))[1])
        cut, kept = await before_links(faded)
        assert cut and all(any(abs(w - 5 - c) < 0.01 for w in whole) for c in cut)
        assert all(k in whole for k in kept[1:])
