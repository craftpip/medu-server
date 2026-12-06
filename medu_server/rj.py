"""MĒDU FM's radio jockey and ads: written by a language model, spoken by ComfyUI.

The words come from any OpenAI-compatible server (llama.cpp's llama-server, Ollama, vLLM,
OpenAI itself, …). The voices come from ComfyUI, through its API, with the speech models it
has loaded. A voice is designed once from a description (Qwen3-TTS VoiceDesign); that take is
its reference, and everything it says afterwards is spoken from that reference (Qwen3-TTS
VoiceClone, or Chatterbox), so the RJ sounds like the same person all day. Indic Parler-TTS
speaks from the description each time instead.

Ads written from a web search use SearXNG (self-hosted) or the Brave Search API.

FFmpeg measures what was spoken and makes the MP3s the apps play.
"""
import asyncio
import hashlib
import json
import logging
import re
import subprocess
import time
import uuid
from pathlib import Path

import httpx
from fastapi import HTTPException

logger = logging.getLogger(__name__)

SETTINGS_KEY = "fm_ai"
SAMPLE_RATE = 44100
# Spoken words per second, to ask the writer for about the right length.
WORDS_PER_SECOND = 2.6
# How far a link may be sped up or slowed down to fit its slot.
TEMPO = (0.9, 1.12)
# How long ComfyUI may take over one clip (a cold model load is slow).
COMFY_TIMEOUT = 600
LLM_TIMEOUT = 120

# The speech models MĒDU knows how to drive, by the ComfyUI node that provides each.
ENGINES = {
    "qwen": {
        "label": "Qwen3-TTS 1.7B (design a voice, then clone it)",
        "nodes": ["FB_Qwen3TTSVoiceDesign", "FB_Qwen3TTSVoiceClone"],
        "about": "Recommended. A voice made from a description, then the same voice for "
                 "every link and ad. English, Chinese, Japanese, Korean, German, French, "
                 "Russian, Portuguese, Spanish, Italian.",
    },
    "chatterbox": {
        "label": "Chatterbox Multilingual",
        "nodes": ["FB_Qwen3TTSVoiceDesign", "ChatterboxMTLTTS"],
        "about": "Lively delivery, 23 languages (Hindi too). The voice is designed with "
                 "Qwen3-TTS, then Chatterbox speaks in it.",
    },
    "indic_parler": {
        "label": "Indic Parler-TTS",
        "nodes": ["IndicParlerTTS"],
        "about": "Hindi and 20 other Indian languages, and English. Speaks from the "
                 "description each time, so the voice varies a little.",
    },
}
# Other speech nodes worth showing when ComfyUI has them, though MĒDU doesn't drive them.
OTHER_NODES = {"SeedVCRun": "Seed-VC (voice conversion, not text to speech)",
               "FB_Qwen3TTSCustomVoice": "Qwen3-TTS CustomVoice"}

# Languages a station can speak: (name for Qwen3-TTS, Chatterbox's code, Indic Parler can).
LANGUAGES = {
    "English": ("English", "en", True), "Hindi": (None, "hi", True),
    "Spanish": ("Spanish", "es", False), "French": ("French", "fr", False),
    "German": ("German", "de", False), "Italian": ("Italian", "it", False),
    "Portuguese": ("Portuguese", "pt", False), "Russian": ("Russian", "ru", False),
    "Japanese": ("Japanese", "ja", False), "Korean": ("Korean", "ko", False),
    "Chinese": ("Chinese", "zh", False), "Arabic": (None, "ar", False),
    "Tamil": (None, None, True), "Telugu": (None, None, True), "Bengali": (None, None, True),
    "Marathi": (None, None, True), "Kannada": (None, None, True),
    "Malayalam": (None, None, True), "Gujarati": (None, None, True),
}

# What the RJ says in a break: one kind each time.
LINK_KINDS = {
    "that_was": ("That was", "Back-announce the song or songs that just played: title and "
                 "artist, and a word about them."),
    "coming_up": ("Coming up", "Introduce the next song: title and artist, and build a "
                  "little anticipation for it."),
    "link": ("That was and coming up", "The classic link: say what just played, then "
             "introduce the next song."),
    "back_to_back": ("Back-to-back", "Recap the run of songs that just played, naming each "
                     "artist, then tease what's next."),
    "station_id": ("Station ID", "A station ident: the station's name and frequency, what "
                   "it plays, and that the listener is in the right place. Mention the next "
                   "song only in passing."),
    "time_check": ("Time check", "A time check: say the time and the day in a natural "
                   "radio way, then lead into the next song."),
    "artist_story": ("Artist story", "Tell one short, true, interesting fact about the "
                     "artist of the song that just played or the next one (only facts you "
                     "are sure of, or from the search results given), then lead into the "
                     "next song."),
    "joke": ("Joke", "Tell one short, clean, genuinely funny joke or witty bit (about music, "
             "radio, the time of day, the songs or the listeners) with a proper punchline, "
             "then lead into the next song."),
    "news": ("From the web", "Talk about what the web search results given say (news, a "
             "trend, anything the show's brief asks about), in the way the brief asks: "
             "seriously, or poking fun. Only what the results say. Then lead into the next "
             "song."),
    "dedication": ("Dedication / mood", "Talk to the listeners about the moment: the mood, "
                   "the time of day, what they might be doing; maybe dedicate the next song "
                   "to them. Then introduce it."),
}
STYLES = {
    "morning": ("Morning show", "Bright, fast and upbeat, like a breakfast-show host.",
                "an energetic, bright and cheerful"),
    "late_night": ("Late night", "Slow, warm and intimate, like a late-night host.",
                   "a slow, warm, intimate and relaxed"),
    "classic": ("Classic", "Friendly and natural, like a daytime FM host.",
                "a friendly, natural"),
    "minimal": ("Minimal", "Very brief: just the names and the station, no chatter.",
                "a calm, clear"),
}
DEFAULT_DESCRIPTION = ("A warm, upbeat FM radio host in their late twenties, smiling while "
                       "they talk, energetic but smooth, clear studio microphone, lively "
                       "radio delivery.")
# What a new voice says for its reference take.
REFERENCE_TEXT = ("Hey, good evening and welcome back! You're listening to the best music "
                  "in town, all night long. That was a big one, and coming up next, "
                  "something you're going to love. Stay right here with me.")


def default_settings():
    return {
        "llm": {"url": "", "model": "", "key": ""},
        "comfyui": {"url": "", "keep_loaded": True},
        "search": {"provider": "", "url": "", "key": ""},
        "voices": [],
    }


def words_for(seconds):
    return max(8, round(seconds * WORDS_PER_SECOND))


def spoken(text):
    """What a language model wrote, as words to speak: no reasoning, markup, stage
    directions or quotes around it."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S | re.I)
    text = re.sub(r"<think>.*", "", text, flags=re.S | re.I)
    text = re.sub(r"\[[^\]]*\]|\*[^*]*\*|\([^)]*(music|sfx|sound|pause|laugh)[^)]*\)", " ",
                  text, flags=re.I)
    text = re.sub(r"\((\s*[\w'-]+){1,4}\s*\)", " ", text)  # "(sigh)", "(laughs softly)"
    # A speaker's label: "RJ Sam: ...", "Announcer: ...".
    text = re.sub(r"^\s*(rj|dj|host|announcer|narrator|voice ?over|speaker|ad)\b[^:\n]{0,30}:\s+",
                  "", text.strip(), flags=re.I)
    text = re.sub(r"[#_~`>]|https?://\S+", " ", text)
    text = re.sub(r"\s+", " ", text).strip().strip('"“”\'')
    # Capitals at the start of sentences, and "I", for a model that writes all lower case.
    text = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m[1] + m[2].upper(), text)
    return re.sub(r"\bi\b", "I", text)


def untidy(text):
    """Whether a model's text would read badly aloud: shouting in capitals, Every Word
    Capitalised, or long runs without punctuation."""
    letters = [c for c in text if c.isalpha()]
    words = text.split()
    if not words:
        return False
    if letters and sum(c.isupper() for c in letters) / len(letters) > 0.5:
        return True
    if len(words) >= 8 and sum(w[:1].isupper() for w in words) / len(words) > 0.7:
        return True
    return len(words) / max(1, len(re.findall(r"[.!?,;:]", text))) > 18


def sentence_case(text):
    text = text.lower()
    text = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m[1] + m[2].upper(), text)
    return re.sub(r"\bi\b", "I", text)


def describe_song(item):
    """A song for the writer: title, artists, album and year."""
    if not item:
        return "unknown"
    artists = ", ".join(item.get("Artists") or [item.get("AlbumArtist") or "unknown"])
    out = f"\"{item.get('Name') or 'unknown'}\" by {artists}"
    if item.get("Album"):
        out += f", from the album \"{item['Album']}\""
    if item.get("ProductionYear"):
        out += f" ({item['ProductionYear']})"
    return out


def time_words(moment):
    part = ("early morning" if moment.tm_hour < 5 else "morning" if moment.tm_hour < 12
            else "afternoon" if moment.tm_hour < 17 else "evening" if moment.tm_hour < 21
            else "night")
    return time.strftime(f"%-I:%M %p on %A ({part})", moment)


# ---------------------------------------------------------------------- audio (FFmpeg)

def decode(ffmpeg, data):
    """Any audio as mono 16-bit PCM at SAMPLE_RATE."""
    run = subprocess.run([ffmpeg, "-v", "error", "-i", "pipe:0", "-ac", "1", "-ar",
                          str(SAMPLE_RATE), "-f", "s16le", "pipe:1"],
                         input=data, capture_output=True, timeout=120)
    if run.returncode or not run.stdout:
        raise HTTPException(502, "The audio couldn't be read: "
                            + run.stderr.decode(errors="replace")[-200:])
    return run.stdout


def length_of(pcm):
    return len(pcm) / (2 * SAMPLE_RATE)


def trimmed(ffmpeg, pcm):
    """Silence at either end cut off."""
    run = subprocess.run([ffmpeg, "-v", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE),
                          "-ac", "1", "-i", "pipe:0", "-af",
                          "silenceremove=start_periods=1:start_threshold=-45dB,areverse,"
                          "silenceremove=start_periods=1:start_threshold=-45dB,areverse",
                          "-f", "s16le", "pipe:1"], input=pcm, capture_output=True, timeout=120)
    return run.stdout if run.returncode == 0 and run.stdout else pcm


def encode(ffmpeg, pcm, path, seconds=None, tempo=1.0):
    """PCM to an MP3 at `path`, `tempo` times as fast, padded or cut to exactly `seconds`.
    Loudness is evened out so links and ads sit level with the music."""
    filters = ["loudnorm=I=-16:TP=-1.5:LRA=11"]
    if abs(tempo - 1) > 0.005:
        filters.insert(0, f"atempo={tempo:.4f}")
    if seconds is not None:
        fade = max(0, seconds - 0.3)
        filters += ["apad", f"atrim=0:{seconds:.3f}", f"afade=t=out:st={fade:.3f}:d=0.3"]
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    run = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "s16le", "-ar", str(SAMPLE_RATE),
                          "-ac", "1", "-i", "pipe:0", "-af", ",".join(filters), "-ar",
                          str(SAMPLE_RATE), "-ac", "2", "-b:a", "192k", "-f", "mp3",
                          str(partial)], input=pcm, capture_output=True, timeout=300)
    if run.returncode:
        partial.unlink(missing_ok=True)
        raise HTTPException(500, "The audio couldn't be made: "
                            + run.stderr.decode(errors="replace")[-200:])
    partial.replace(path)
    return path


def silence(ffmpeg, path, seconds):
    return encode(ffmpeg, b"\0\0" * int(SAMPLE_RATE * 0.1), path, seconds)


def fit(seconds, spoken_seconds):
    """How fast to play speech of `spoken_seconds` in a slot of `seconds`: None if it can't
    be made to fit (it is too long even sped up), else the tempo (1 or more if it is long,
    a little below 1 if it is short; any rest is silence)."""
    if spoken_seconds <= 0:
        return None
    need = spoken_seconds / seconds
    if need > TEMPO[1]:
        return None
    return max(TEMPO[0], need) if need < 1 else need


# ---------------------------------------------------------------------- the AI

class AI:
    """The language model, web search and ComfyUI, as an administrator set them up."""

    def __init__(self, catalogue, ffmpeg="ffmpeg", transport=None, audio_dir=None):
        self.catalogue, self.ffmpeg = catalogue, ffmpeg
        self.http = httpx.AsyncClient(trust_env=False, transport=transport,
                                      timeout=httpx.Timeout(60, connect=10))
        self.audio_dir = Path(audio_dir or "data/fm_audio")
        self.comfy_lock = asyncio.Lock()  # one clip at a time: ComfyUI has one GPU
        self.poll = 1.0  # seconds between asking ComfyUI whether a clip is done

    async def close(self):
        await self.http.aclose()

    # ------------------------------------------------------------------ settings

    def settings(self):
        stored = self.catalogue.meta(SETTINGS_KEY)
        out = default_settings()
        if stored:
            for name, value in json.loads(stored).items():
                if isinstance(out.get(name), dict) and isinstance(value, dict):
                    out[name].update(value)
                else:
                    out[name] = value
        return out

    def public(self):
        """The settings for the dashboard: keys are never sent back, only whether set."""
        data = self.settings()
        for part in ("llm", "search"):
            data[part]["key_set"] = bool(data[part].pop("key", ""))
        data["voices"] = [self._voice_out(v) for v in data["voices"]]
        data["engines"] = {k: {"label": v["label"], "about": v["about"]}
                           for k, v in ENGINES.items()}
        data["languages"] = list(LANGUAGES)
        data["link_kinds"] = {k: v[0] for k, v in LINK_KINDS.items()}
        data["styles"] = {k: v[0] for k, v in STYLES.items()}
        data["ready"] = self.ready()
        return data

    @staticmethod
    def _voice_out(voice):
        return {k: voice.get(k) for k in ("id", "name", "engine", "description", "text",
                                          "ready", "created", "error")}

    def save(self, changes):
        """Change the connections (llm, comfyui, search). A key left empty keeps the one
        stored; `clear_key` removes it."""
        data = self.settings()
        for part in ("llm", "comfyui", "search"):
            if part not in changes:
                continue
            new = dict(changes[part])
            if new.pop("clear_key", False):
                new["key"] = ""
            elif not new.get("key"):
                new.pop("key", None)
            data[part].update(new)
        self._store(data)
        return self.public()

    def _store(self, data):
        self.catalogue.set_meta(SETTINGS_KEY, json.dumps(data))

    def ready(self):
        """What is set up: {writer, voice, search}."""
        data = self.settings()
        return {"writer": bool(data["llm"]["url"] and data["llm"]["model"]),
                "comfyui": bool(data["comfyui"]["url"]),
                "voices": sum(1 for v in data["voices"] if v.get("ready")),
                "search": bool(data["search"]["provider"])}

    def voice(self, voice_id):
        for voice in self.settings()["voices"]:
            if voice["id"] == voice_id:
                return voice
        return None

    def default_voice(self):
        return next((v for v in self.settings()["voices"] if v.get("ready")), None)

    def _put_voice(self, voice):
        data = self.settings()
        data["voices"] = [v for v in data["voices"] if v["id"] != voice["id"]] + [voice]
        self._store(data)

    def delete_voice(self, voice_id):
        data = self.settings()
        if not any(v["id"] == voice_id for v in data["voices"]):
            raise HTTPException(404, "No such voice")
        data["voices"] = [v for v in data["voices"] if v["id"] != voice_id]
        self._store(data)
        (self.audio_dir / "voices" / f"{voice_id}.mp3").unlink(missing_ok=True)

    # ------------------------------------------------------------------ checks

    async def check(self):
        """Try every connection: which speech models ComfyUI has, whether the language
        model answers, whether search works."""
        data = self.settings()
        out = {"comfyui": {"ok": False}, "llm": {"ok": False}, "search": {"ok": False}}
        if data["comfyui"]["url"]:
            try:
                out["comfyui"] = {"ok": True, **await self.models()}
            except HTTPException as error:
                out["comfyui"] = {"ok": False, "error": error.detail}
        else:
            out["comfyui"]["error"] = "Not set up"
        if data["llm"]["url"]:
            try:
                started = time.monotonic()
                said = await self.chat("Reply with the single word: ready", "Are you there?",
                                       max_tokens=200)
                out["llm"] = {"ok": True, "reply": said[:80],
                              "seconds": round(time.monotonic() - started, 1)}
                try:
                    out["llm"]["models"] = await self.llm_models()
                except HTTPException:
                    pass
            except HTTPException as error:
                out["llm"] = {"ok": False, "error": error.detail}
        else:
            out["llm"]["error"] = "Not set up"
        if data["search"]["provider"]:
            try:
                found = await self.search("radio")
                out["search"] = {"ok": bool(found), "results": len(found)}
            except HTTPException as error:
                out["search"] = {"ok": False, "error": error.detail}
        else:
            out["search"]["error"] = "Not set up"
        return out

    # ------------------------------------------------------------------ language model

    def _llm(self):
        llm = self.settings()["llm"]
        if not llm["url"] or not llm["model"]:
            raise HTTPException(503, "Set up a language model first (FM stations → AI).")
        base = llm["url"].rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        headers = {"Authorization": f"Bearer {llm['key']}"} if llm.get("key") else {}
        return base, llm["model"], headers

    async def llm_models(self):
        base, _, headers = self._llm()
        try:
            response = await self.http.get(base + "/models", headers=headers, timeout=15)
            response.raise_for_status()
            return [m.get("id") for m in response.json().get("data", []) if m.get("id")][:50]
        except (httpx.HTTPError, ValueError) as error:
            raise HTTPException(502, f"The language model's list couldn't be read: {error}")

    async def chat(self, system, user, max_tokens=2000):
        """What the language model says. A reasoning model thinks first, out of the same
        budget: an answer cut off for want of tokens is asked for again with more."""
        base, model, headers = self._llm()
        for budget in (max_tokens, max_tokens * 3):
            body = {"model": model, "temperature": 0.9, "max_tokens": budget,
                    "messages": [{"role": "system", "content": system},
                                 {"role": "user", "content": user}]}
            try:
                response = await self.http.post(base + "/chat/completions", json=body,
                                                headers=headers, timeout=LLM_TIMEOUT)
            except httpx.HTTPError as error:
                raise HTTPException(502, f"The language model can't be reached: {error}") \
                    from None
            if response.status_code >= 400:
                raise HTTPException(502, "The language model answered "
                                    f"{response.status_code}: " + response.text[:200])
            try:
                choice = response.json()["choices"][0]
                message = choice["message"]
            except (ValueError, KeyError, IndexError, TypeError):
                raise HTTPException(502, "The language model's answer couldn't be read") \
                    from None
            if choice.get("finish_reason") != "length":
                break
        else:
            raise HTTPException(502, "The language model ran out of room before it finished")
        text = spoken(message.get("content") or "")
        if not text:
            raise HTTPException(502, "The language model wrote nothing to say")
        return text

    # ------------------------------------------------------------------ web search

    async def search(self, query, count=6):
        """[{title, url, content}] from the web."""
        found = self.settings()["search"]
        try:
            if found["provider"] == "searxng":
                if not found["url"]:
                    raise HTTPException(503, "Give SearXNG's address")
                response = await self.http.get(found["url"].rstrip("/") + "/search",
                                               params={"q": query, "format": "json"},
                                               timeout=20)
                response.raise_for_status()
                rows = response.json().get("results", [])
                return [{"title": r.get("title", ""), "url": r.get("url", ""),
                         "content": r.get("content", "")} for r in rows[:count]]
            if found["provider"] == "navigator":
                if not found["url"] or not found.get("key"):
                    raise HTTPException(503, "Give Navigator's address and an API key")
                response = await self.http.post(
                    found["url"].rstrip("/") + ("" if found["url"].rstrip("/").endswith("/mcp")
                                                else "/mcp"),
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": "web_search",
                        "arguments": {"queries": [query], "limit": count}}},
                    headers={"Authorization": f"Bearer {found['key']}",
                             "Accept": "application/json, text/event-stream"}, timeout=90)
                response.raise_for_status()
                body = response.json()
                if body.get("error"):
                    raise HTTPException(502, "Navigator: " + str(body["error"].get("message")))
                text = "\n".join(c.get("text", "") for c in
                                 (body.get("result") or {}).get("content", [])
                                 if c.get("type") == "text").strip()
                if not text or "No results returned" in text[:400] and "](" not in text:
                    return []
                return [{"title": "Navigator", "content": text[:5000],
                         "url": next(iter(re.findall(r"https?://[^\s)>\]]+", text)), "")}]
            if found["provider"] == "brave":
                if not found.get("key"):
                    raise HTTPException(503, "Give a Brave Search API key")
                response = await self.http.get(
                    "https://api.search.brave.com/res/v1/web/search",
                    params={"q": query, "count": count},
                    headers={"X-Subscription-Token": found["key"],
                             "Accept": "application/json"}, timeout=20)
                response.raise_for_status()
                rows = response.json().get("web", {}).get("results", [])
                return [{"title": r.get("title", ""), "url": r.get("url", ""),
                         "content": re.sub(r"<[^>]+>", "", r.get("description", ""))}
                        for r in rows[:count]]
        except httpx.HTTPError as error:
            raise HTTPException(502, f"The web search failed: {error}") from None
        except ValueError:
            raise HTTPException(502, "The web search's answer couldn't be read") from None
        raise HTTPException(503, "Set up web search first (FM stations → AI).")

    # ------------------------------------------------------------------ ComfyUI

    def _comfy(self):
        url = self.settings()["comfyui"]["url"]
        if not url:
            raise HTTPException(503, "Give ComfyUI's address first (FM stations → AI).")
        return url.rstrip("/")

    async def models(self):
        """The speech models ComfyUI has loaded: {engines: [{id, label, about, ready,
        missing}], others: [names], recommended}."""
        base = self._comfy()
        try:
            response = await self.http.get(base + "/object_info", timeout=30)
            response.raise_for_status()
            nodes = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise HTTPException(502, f"ComfyUI can't be reached: {error}") from None
        engines = []
        for name, engine in ENGINES.items():
            missing = [n for n in engine["nodes"] if n not in nodes]
            engines.append({"id": name, "label": engine["label"], "about": engine["about"],
                            "ready": not missing, "missing": missing})
        ready = [e["id"] for e in engines if e["ready"]]
        return {"engines": engines,
                "others": [label for node, label in OTHER_NODES.items() if node in nodes],
                "recommended": ready[0] if ready else None}

    async def _run(self, graph):
        """Run a ComfyUI graph that saves one audio file; its bytes."""
        base = self._comfy()
        async with self.comfy_lock:
            try:
                response = await self.http.post(base + "/prompt", json={
                    "prompt": graph, "client_id": "medu-fm"}, timeout=30)
            except httpx.HTTPError as error:
                raise HTTPException(502, f"ComfyUI can't be reached: {error}") from None
            if response.status_code >= 400:
                raise HTTPException(502, "ComfyUI refused the job: " + response.text[:300])
            prompt_id = response.json()["prompt_id"]
            started = time.monotonic()
            while True:
                await asyncio.sleep(self.poll)
                try:
                    history = (await self.http.get(f"{base}/history/{prompt_id}",
                                                   timeout=30)).json()
                except (httpx.HTTPError, ValueError):
                    history = {}
                entry = history.get(prompt_id)
                if entry:
                    break
                if time.monotonic() - started > COMFY_TIMEOUT:
                    raise HTTPException(504, "ComfyUI took too long")
        status = entry.get("status") or {}
        if status.get("status_str") == "error":
            message = next((m[1].get("exception_message") for m in status.get("messages", [])
                            if m[0] == "execution_error"), "")
            raise HTTPException(502, f"ComfyUI failed: {message or 'unknown error'}"[:300])
        files = [a for out in (entry.get("outputs") or {}).values()
                 for a in out.get("audio", []) if a.get("type", "output") == "output"]
        if not files:
            raise HTTPException(502, "ComfyUI saved no audio")
        audio = files[0]
        response = await self.http.get(base + "/view", params={
            "filename": audio["filename"], "subfolder": audio.get("subfolder", ""),
            "type": audio.get("type", "output")}, timeout=60)
        if response.status_code >= 400:
            raise HTTPException(502, "ComfyUI's audio couldn't be fetched")
        return response.content

    async def _upload(self, data, name):
        """Put a file in ComfyUI's input folder (medu_fm/name); what LoadAudio calls it."""
        base = self._comfy()
        try:
            response = await self.http.post(
                base + "/upload/image", files={"image": (name, data, "audio/flac")},
                data={"subfolder": "medu_fm", "type": "input", "overwrite": "true"},
                timeout=60)
            response.raise_for_status()
            saved = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise HTTPException(502, f"The voice couldn't be sent to ComfyUI: {error}") from None
        return f"{saved.get('subfolder') or 'medu_fm'}/{saved.get('name') or name}"

    def _unload(self):
        return not self.settings()["comfyui"].get("keep_loaded", True)

    def _save(self, source):
        return {"class_type": "SaveAudio", "inputs": {
            "audio": [source, 0], "filename_prefix": "medu_fm/clip"}}

    async def design(self, text, description, language="English", seed=None):
        """A new voice from a description (Qwen3-TTS VoiceDesign): its audio."""
        return await self._run({
            "1": {"class_type": "FB_Qwen3TTSVoiceDesign", "inputs": {
                "text": text, "instruct": description, "model_choice": "1.7B",
                "device": "auto", "precision": "bf16",
                "language": (LANGUAGES.get(language) or ("English",))[0] or "Auto",
                "seed": seed if seed is not None else int(time.time()) % 2**31,
                "attention": "sdpa", "unload_model_after_generate": self._unload()}},
            "2": self._save("1")})

    async def speak(self, voice, text, language="English", style="classic"):
        """`text` in `voice`: the audio ComfyUI made."""
        engine = voice.get("engine", "qwen")
        qwen, code, indic = LANGUAGES.get(language) or LANGUAGES["English"]
        seed = int(hashlib.sha256(text.encode()).hexdigest()[:8], 16)
        if engine == "indic_parler" or (engine == "qwen" and not qwen and indic):
            delivery = STYLES.get(style, STYLES["classic"])[2]
            return await self._run({
                "1": {"class_type": "IndicParlerTTS", "inputs": {
                    "text": text, "seed": seed, "temperature": 1.0, "precision": "fp32",
                    "description": f"{voice['description']} Speaks in {delivery} way, "
                                   "very clear audio, close to the microphone.",
                    "unload_model": self._unload()}},
                "2": self._save("1")})
        if not voice.get("reference"):
            raise HTTPException(409, f"The voice \"{voice.get('name')}\" isn't made yet.")
        load = {"class_type": "LoadAudio", "inputs": {"audio": voice["reference"]}}
        if engine == "chatterbox" or not qwen:
            if not code:
                raise HTTPException(422, f"{language} needs Indic Parler-TTS.")
            lively = {"morning": 0.75, "late_night": 0.4, "minimal": 0.35}.get(style, 0.55)
            return await self._run({"1": load, "2": {"class_type": "ChatterboxMTLTTS", "inputs": {
                "model_pack_name": "resembleai_default_voice",
                "model_version": "t3_mtl23ls_v3.safetensors", "language": code,
                "text": text, "exaggeration": lively, "temperature": 0.8,
                "cfg_weight": 0.45, "repetition_penalty": 1.2, "min_p": 0.05, "top_p": 1.0,
                "seed": seed, "use_watermark": False, "device": "auto", "dtype": "auto",
                "attention_mode": "sdpa", "crash_protection_template": "hmm ,, {seg} hmm ,,",
                "audio_prompt": ["1", 0]}}, "3": self._save("2")})
        return await self._run({"1": load, "2": {"class_type": "FB_Qwen3TTSVoiceClone", "inputs": {
            "target_text": text, "model_choice": "1.7B", "device": "auto",
            "precision": "bf16", "language": qwen, "ref_audio": ["1", 0],
            "ref_text": voice.get("text") or "", "x_vector_only": not voice.get("text"),
            "seed": seed % 2**31, "attention": "sdpa",
            "unload_model_after_generate": self._unload()}}, "3": self._save("2")})

    # ------------------------------------------------------------------ voices

    async def make_voice(self, name, description, engine="qwen", language="English",
                         voice_id=None):
        """Design a voice from its description, and keep that take as its reference."""
        if engine not in ENGINES:
            raise HTTPException(422, "Unknown voice model")
        voice = (self.voice(voice_id) if voice_id else None) or {
            "id": uuid.uuid4().hex, "created": int(time.time() * 1000)}
        voice.update(name=name, description=description, engine=engine, language=language,
                     ready=False, error="")
        if engine == "indic_parler":
            voice["text"] = REFERENCE_TEXT
            audio = await self.speak(voice, REFERENCE_TEXT, language)
        else:
            text = REFERENCE_TEXT
            if language != "English":
                try:
                    text = await self.chat(
                        f"Translate into {language}. Reply with the translation only.",
                        REFERENCE_TEXT, max_tokens=300)
                except HTTPException:
                    pass
            audio = await self.design(text, description, language)
            pcm = await asyncio.to_thread(decode, self.ffmpeg, audio)
            flac = await asyncio.to_thread(subprocess.run, [
                self.ffmpeg, "-v", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
                "-i", "pipe:0", "-f", "flac", "pipe:1"], input=pcm, capture_output=True)
            voice["reference"] = await self._upload(flac.stdout, f"voice-{voice['id']}.flac")
            voice["text"] = text
        pcm = await asyncio.to_thread(decode, self.ffmpeg, audio)
        await asyncio.to_thread(encode, self.ffmpeg, pcm,
                                self.audio_dir / "voices" / f"{voice['id']}.mp3")
        voice["ready"] = True
        self._put_voice(voice)
        return self._voice_out(voice)

    def voice_audio(self, voice_id):
        path = self.audio_dir / "voices" / f"{voice_id}.mp3"
        if not path.is_file():
            raise HTTPException(404, "That voice has no sample")
        return path

    # ------------------------------------------------------------------ links and ads

    async def write_link(self, station, rj, kind, before, after, moment=None, notes="",
                         words=None):
        """What the RJ says in a break of `kind`, between the songs `before` (the run that
        just played, oldest first) and the song `after`."""
        seconds = rj.get("seconds", 15)
        words = words or words_for(seconds)
        style = STYLES.get(rj.get("style"), STYLES["classic"])
        where = " ".join(filter(None, [station.get("frequency"), station.get("name")]))
        about = " ".join(filter(None, [
            f"You are {rj.get('name') or 'the RJ'}, the radio jockey on {where}, a music "
            "radio station.", station.get("description"), f"Your style: {style[1]}",
            rj.get("persona"),
            f"The producer's brief for the show (follow it closely):\n{rj['prompt']}"
            if rj.get("prompt") else ""]))
        system = (
            f"{about}\n"
            f"Write exactly what you say on air, in {rj.get('language') or 'English'}: "
            f"spoken words only, about {words} words ({seconds} seconds). A speech engine "
            "reads it aloud, so write normal sentences with capital letters and full "
            "punctuation, finish every sentence, and write numbers and times as words a "
            "person says. No stage directions, sound effects, emojis, hashtags, lists or "
            "quotation marks around the whole thing. Never invent song titles or facts. "
            "Sound like a real FM host, not an assistant.")
        lines = [f"This break: {LINK_KINDS[kind][1]}",
                 f"Time now: {time_words(moment or time.localtime())} (say the time only "
                 "if this break is a time check; a greeting for the time of day is fine).",
                 "Just played (oldest first): " + ("; ".join(describe_song(i) for i in before)
                                                   or "nothing yet: the show is starting"),
                 f"Playing next: {describe_song(after)}."]
        if notes:
            lines.append(f"Search results you may use:\n{notes}")
        text = await self.chat(system, "\n".join(lines), max_tokens=2000)
        songs = [i for i in [*before, after] if i]
        names = [station.get("name"), rj.get("name"),
                 *[n for i in songs for n in [i.get("Name"), *(i.get("Artists") or [])]]]
        return await self.tidy(text, names)

    async def tidy(self, text, names=()):
        """Text the speech engine can read well: one that is shouting, Title Cased or
        unpunctuated goes back to the language model to be fixed, word for word."""
        if not untidy(text):
            return text
        try:
            fixed = await self.chat(
                "Fix the capitalisation and punctuation of this text for a speech engine: "
                "normal sentence case (capitals only for sentence starts, names and "
                "brands), full stops, commas, question and exclamation marks. Keep every "
                "word. Reply with the fixed text only.", text, max_tokens=2000)
            if not untidy(fixed) and abs(len(fixed.split()) - len(text.split())) <= 6:
                return fixed
        except HTTPException:
            pass
        out = sentence_case(text)
        for name in names:
            if name:
                out = re.sub(re.escape(name), name, out, flags=re.I)
        return out

    async def web_notes(self, query):
        """What a web search finds, as notes for the writer; "" without search."""
        if not query or not self.settings()["search"]["provider"]:
            return ""
        try:
            found = await self.search(query)
        except HTTPException as error:
            logger.warning("FM web search failed: %s", error.detail)
            return ""
        return "\n".join(f"- {r['title']}: {r['content']}" for r in found[:6])[:5000]

    async def query_for(self, brief, about="the next radio link"):
        """A web search query for `about`, made by the language model from `brief`."""
        said = await self.chat(
            "You write one web search query. Reply with the query only, no quotes.",
            f"Today is {time.strftime('%A %d %B %Y')}. Write the best web search query to "
            f"find fresh material for {about}, following this brief:\n{brief}",
            max_tokens=1500)
        return said.strip().strip('"')[:200]

    async def artist_notes(self, item):
        """A few lines from the web about an artist, for an artist story; "" without
        search."""
        if not item or not self.settings()["search"]["provider"]:
            return ""
        artist = ", ".join(item.get("Artists") or [item.get("AlbumArtist") or ""]).strip()
        if not artist:
            return ""
        try:
            found = await self.search(f"{artist} musician facts")
        except HTTPException:
            return ""
        return "\n".join(f"- {r['title']}: {r['content']}" for r in found[:5])

    async def write_ad(self, ad, station=None):
        """An ad's script: as written; from its prompt (kind "ai"), looking things up on the
        web first if it says so; or from a web search (kind "search"). Returns (text,
        sources)."""
        if ad["kind"] == "ai":
            notes, sources = "", []
            if ad.get("web"):
                query = ad.get("query") or await self.query_for(
                    ad["prompt"], "a radio news item" if ad.get("spot") == "news"
                    else "a radio ad")
                found = await self.search(query)
                notes = "\n".join(f"- {r['title']} ({r['url']}): {r['content']}"
                                  for r in found)[:5000]
                sources = [r["url"] for r in found if r.get("url")]
            text = await self.chat(
                self._ad_system(ad, station),
                f"The ad, as the producer wants it (follow it closely, tone included):\n"
                f"{ad['prompt']}" + (f"\n\nWhat the web says now (use it as the brief "
                                     f"asks):\n{notes}" if notes else ""),
                max_tokens=2000)
            return await self.tidy(text, [ad.get("name"), (station or {}).get("name")]), sources
        if ad["kind"] == "script":
            if ad.get("rewrite"):
                text = await self.chat(
                    self._ad_system(ad, station), f"Turn this into the ad, keeping every fact:\n"
                    f"{ad['text']}", max_tokens=2000)
                return text, []
            return spoken(ad["text"]), []
        found = await self.search(ad["query"])
        if not found:
            raise HTTPException(502, f"Nothing was found for \"{ad['query']}\"")
        notes = "\n".join(f"- {r['title']} ({r['url']}): {r['content']}" for r in found)
        text = await self.chat(
            self._ad_system(ad, station),
            f"What the ad is for: {ad.get('brief') or ad['query']}\n"
            f"Use only facts from these web search results:\n{notes}",
            max_tokens=2000)
        return text, [r["url"] for r in found if r.get("url")]

    @staticmethod
    def _ad_system(ad, station=None):
        station = station or {}
        where = " ".join(filter(None, [station.get("frequency"), station.get("name")]))
        rj, ads = station.get("rj") or {}, station.get("ads") or {}
        style = " ".join(filter(None, [
            f"It airs on {where}, a radio station." if where else "",
            station.get("description"),
            f"The station's show brief, whose style and humour the spot must match:\n"
            f"{rj['prompt']}" if rj.get("prompt") else "",
            f"How this station's ads sound: {ads['style']}" if ads.get("style") else ""]))
        words = words_for(ad["seconds"])
        language = ad.get("language") or rj.get("language") or "English"
        if ad.get("spot") == "news":
            job = (f"You write radio news items. Write one {ad['seconds']}-second news item, "
                   f"about {words} words, in {language}, from what you are given, in the "
                   "way the producer asks (straight, or poking fun). Only what the sources "
                   "say: never invent facts, names or numbers.")
        else:
            job = (f"You write radio ads. Write one {ad['seconds']}-second radio ad, about "
                   f"{words} words, in {language}: catchy and clear, naming what is "
                   "advertised early and ending with a call to action. Never invent prices, "
                   "addresses or offers for a real business that aren't in what you are "
                   "given; a made-up or parody product, when the brief asks for one, can be "
                   "as absurd as you like.")
        return (f"{job} {style}\nSpoken words only. A speech engine reads it aloud: normal "
                "sentences with capital letters and full punctuation, numbers as words a "
                "person says. No stage directions, sound effects, emojis or quotation marks "
                "around it.")

    async def render(self, voice, text, path, seconds=None, language="English",
                     style="classic"):
        """Speak `text` in `voice` into an MP3 at `path`. With `seconds`, fitted to exactly
        that long. Returns (how long it was spoken, whether it was made: it isn't when too
        long for `seconds`)."""
        audio = await self.speak(voice, text, language, style)
        pcm = await asyncio.to_thread(decode, self.ffmpeg, audio)
        pcm = await asyncio.to_thread(trimmed, self.ffmpeg, pcm)
        said = length_of(pcm)
        if seconds is None:
            await asyncio.to_thread(encode, self.ffmpeg, pcm, path)
            return said, True
        tempo = fit(seconds, said)
        if tempo is None:
            return said, False
        await asyncio.to_thread(encode, self.ffmpeg, pcm, path, seconds, tempo)
        return said, True

    async def audio_length(self, data):
        return length_of(await asyncio.to_thread(decode, self.ffmpeg, data))
