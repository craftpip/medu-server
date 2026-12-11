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
import contextvars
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

# What a job (an ad, a link, a station's music being made) is doing right now, for the
# dashboard: whoever runs the job sets a function here, and each step tells it.
STAGE = contextvars.ContextVar("fm_stage", default=None)


def stage(text):
    tell = STAGE.get()
    if tell:
        tell(text)

logger = logging.getLogger(__name__)

SETTINGS_KEY = "fm_ai"
SAMPLE_RATE = 44100
# Spoken words per second, to ask the writer for about the right length.
WORDS_PER_SECOND = 2.6
DIALOGUE_WPS = 1.6
# How far a link may be sped up or slowed down to fit its slot.
TEMPO = (0.9, 1.12)
# How long ComfyUI may take over one clip (a cold model load is slow).
COMFY_TIMEOUT = 600
CLONE_SECONDS = 30      # of a recording, kept as a cloned voice's reference
REQUESTS_KEPT = 2000   # the newest requests kept for the dashboard's history
MUSIC_TIMEOUT = 1800  # the music model can take many minutes to load from a slow disk
LLM_TIMEOUT = 120
# How Qwen3-TTS samples a cloned voice: the same for every line a host says.
CLONE_SAMPLING = {"temperature": 0.7, "top_p": 0.9, "top_k": 50, "repetition_penalty": 1.05}
LINE_GAP = 0.22  # seconds between two hosts' lines

# The speech models MĒDU knows how to drive, by the ComfyUI node that provides each.
ENGINES = {
    "voxcpm": {
        "label": "VoxCPM2 (design a voice, then clone it)",
        "nodes": ["VoxCPM_TTS", "VoxCPM_VoiceCloning"],
        "about": "Recommended. Clear and quick, short lines too; a voice made from a "
                 "description, then the same voice for every link and ad. 30 languages, "
                 "Hindi among them.",
    },
    "qwen": {
        "label": "Qwen3-TTS 1.7B (design a voice, then clone it)",
        "nodes": ["FB_Qwen3TTSVoiceDesign", "FB_Qwen3TTSVoiceClone"],
        "about": "A voice made from a description, then the same voice for "
                 "every link and ad. English, Chinese, Japanese, Korean, German, French, "
                 "Russian, Portuguese, Spanish, Italian.",
    },
    "chatterbox": {
        "label": "Chatterbox Multilingual",
        "nodes": ["FB_Qwen3TTSVoiceDesign", "ChatterboxMTLTTS"],
        "about": "Lively delivery, 23 languages (Hindi too). The voice is designed with "
                 "Qwen3-TTS, then Chatterbox speaks in it.",
    },
    "chatterbox_turbo": {
        "label": "Chatterbox Turbo (English)",
        "nodes": ["FB_Qwen3TTSVoiceDesign", "ChatterboxTTS"],
        "about": "English only. Clean on short lines, where Chatterbox Multilingual adds "
                 "sounds. The voice is designed with Qwen3-TTS, then Turbo speaks in it.",
    },
    "indic_parler": {
        "label": "Indic Parler-TTS",
        "nodes": ["IndicParlerTTS"],
        "about": "Hindi and 20 other Indian languages, and English. Speaks from the "
                 "description each time, so the voice varies a little.",
    },
}
# The models that speak from a voice's reference clip: a voice can be switched between them.
CLONERS = ("voxcpm", "qwen", "chatterbox", "chatterbox_turbo")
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


# A cast of ready-made RJ voices, for different shows. Each is designed from its description
# saying its reference line in character, so every clone of it keeps that energy.
CAST = {
    "zara": ("Zara", "Morning show host", "A young woman radio DJ hosting a hit-music "
             "morning show: bursting with excitement, bubbly and cheeky, a big smile you can "
             "hear, fast and punchy delivery with lots of pitch movement, little laughs "
             "between phrases, loud and bright like a top pop radio host.",
             "Good morning, good morning, GOOD morning! You are locked in, and oh my gosh, "
             "have we got a show for you today! Let's go!",
             "the bubbly, excitable lead host who loves a terrible pun"),
    "max": ("Max", "Co-host and hype man", "A young man radio co-host and hype man: loud, "
            "playful and cheeky, laughs easily, high energy, quick comic timing, warm and "
            "friendly, classic top forty radio energy.",
            "Ha! Yes! That one never gets old, does it? Max here, and trust me, the next hour "
            "is absolutely stacked. Turn it up!",
            "the loud, cheeky hype man who teases the other hosts"),
    "dev": ("Dev", "Deadpan producer", "A young man, a radio producer dragged on air: dry, "
            "deadpan and sarcastic, flat delivery with perfect comic timing, slightly "
            "unimpressed, quietly funny.",
            "Yes, hello. It's me. Dev. The coffee machine is still broken, and no, I am not "
            "laughing at that joke. Moving on.",
            "the deadpan producer: one dry, sarcastic line at a time"),
    "luna": ("Luna", "Late-night host", "A woman late-night radio host: soft, velvety and "
             "intimate, slow and relaxed, smiling warmly, breathy and calm, like she is "
             "talking to one person at midnight.",
             "Hey, you. Still awake? Me too. Pour something warm, dim the lights, and stay a "
             "while. This next one is just for us.",
             "the warm, slow late-night host"),
    "rocco": ("Rocco", "Drive-time host", "A man afternoon drive-time radio host: big "
              "confident voice, upbeat and punchy, a showman, rich and resonant, lots of "
              "swagger and fun.",
              "It's five o'clock somewhere, and right here it's the drive home, baby! Windows "
              "down, volume up, let's ride this one out together!",
              "the swaggering drive-time showman"),
    "riya": ("Riya", "Mumbai RJ", "A young Indian woman radio jockey from Mumbai: super "
             "energetic and dramatic, playful Indian English accent, fast and expressive, "
             "giggles, loves gossip and filmi drama.",
             "Hello hello, Mumbai! Kya scene hai? It's your girl Riya, and today's gossip is "
             "so hot, even the chai is getting nervous! Let's go!",
             "the dramatic, gossip-loving Mumbai RJ"),
    "boom": ("Boom", "Trailer announcer", "A booming, deep male movie-trailer announcer: "
             "huge, dramatic and over the top, slow and powerful, every word an event.",
             "In a world where the coffee machine has been broken since twenty nineteen, one "
             "radio station dared to keep playing the hits.",
             "the booming trailer voice, for station idents and big ads"),
}
# The music a station's beds and stings are made from, by show style (ACE-Step tags).
MUSIC = {
    "morning": "upbeat modern pop, bright synth plucks, punchy four-on-the-floor drums, warm "
               "bass, feel-good, energetic",
    "late_night": "smooth late-night lo-fi r&b, soft keys, mellow bass, gentle brushed drums, "
                  "warm and intimate",
    "classic": "feel-good pop rock, clean guitars, steady drums, bright and friendly",
    "minimal": "minimal ambient electronic, soft pads, light pulse, calm",
}
# The bed library: music files in <audio>/beds/<mood>/ (royalty-free tracks the administrator
# put there). A station's links and ads each play over a random stretch of a random one.
BED_MOODS = {"morning": "upbeat", "classic": "upbeat", "late_night": "chill",
             "minimal": "chill"}
BED_SECONDS = 32
STING_SECONDS = 5
BED_LEVEL = 0.32  # the bed's level under the voices (and full in the gaps between them)
LEAD_IN = 1.2  # the bed alone before the voices start
# How radio processes a voice: harsh "s" sounds turned down first (after the compressor a
# de-esser crackles), rumble cut, a compressor that keeps it up front, presence, a limiter.
# Then as loud as pop records.
VOICE_CHAIN = ("deesser=i=0.5:m=0.6:f=0.5,highpass=f=90,acompressor=threshold=-22dB:ratio=4:"
               "attack=4:release=90:makeup=5,equalizer=f=180:t=q:w=1:g=1.5,"
               "equalizer=f=3200:t=q:w=1.2:g=3,alimiter=limit=0.95:level=false")
CHATTERBOX_SHORT = 21  # letters; see `speak`
LOUDNESS = "loudnorm=I=-14:TP=-1:LRA=9"
TAIL = 1.8  # the bed alone after they finish, fading out


def default_settings():
    return {
        "llm": {"url": "", "model": "", "key": ""},
        # `engine`: the voice model new voices are made with ("": Qwen3-TTS).
        "comfyui": {"url": "", "keep_loaded": True, "engine": ""},
        "search": {"provider": "", "url": "", "key": ""},
        "voices": [],
        # Radio jockeys made on their own (dashboard → Voices), for stations to pick:
        # [{id, name, voice_id, persona, style, language, created}].
        "rjs": [],
    }


def words_for(seconds, hosts=1):
    """About how many words fit in `seconds`: fewer in a conversation, whose turns,
    reactions and pauses take time (three hosts spoke 52 words in 31 seconds)."""
    return max(8, round(seconds * (WORDS_PER_SECOND if hosts < 2 else DIALOGUE_WPS)))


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


def title_of(item):
    """A song's title as a host says it: without its artist in front ("Jordin Sparks -
    Tattoo" is "Tattoo") and without "(Official Video)" and the like."""
    title = (item.get("Name") or "").strip()
    artists = [a.casefold() for a in [*(item.get("Artists") or []),
                                      item.get("AlbumArtist") or ""] if a]
    parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
    if len(parts) == 2 and parts[1]:
        front = parts[0].casefold()
        if any(a in front or front in a for a in artists) or not artists:
            title = parts[1]
    title = re.sub(r"\s*[\(\[][^\)\]]*(official|video|audio|lyric|visuali[sz]er|remaster|"
                   r"\bhd\b|\bhq\b|4k)[^\)\]]*[\)\]]", "", title, flags=re.I).strip()
    return title or (item.get("Name") or "unknown")


def artists_of(item):
    return ", ".join(item.get("Artists") or [item.get("AlbumArtist") or "unknown"])


def refusal(text):
    """Whether the language model wrote about the job instead of doing it ("I cannot write
    this because the results…"): never something to put on air."""
    return bool(re.search(
        r"\b(i (cannot|can't|can not|am unable to|'m unable to|am not able to) (write|"
        r"provide|create|generate|produce|fulfil|fulfill|comply|help|find|do that)|as an ai|"
        r"i'm sorry, but|provided (web |search )?results|search results (do not|don't|contain)|"
        r"no (relevant )?(information|results) (was|were|is|are))\b", text, flags=re.I))


def describe_song(item):
    """A song for the writer: title, artists, album and year."""
    if not item:
        return "unknown"
    artists = artists_of(item)
    out = f"\"{title_of(item)}\" by {artists}"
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


def encode(ffmpeg, pcm, path, seconds=None, tempo=1.0, voice=True):
    """PCM to an MP3 at `path`, `tempo` times as fast, padded or cut to exactly `seconds`.
    Loudness is evened out so links and ads sit level with the music."""
    filters = [VOICE_CHAIN, LOUDNESS] if voice else [LOUDNESS]  # music isn't a voice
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


def produce(ffmpeg, voice_pcm, path, seconds=None, tempo=1.0, bed=None, sting=None,
            bed_at=0.0, bed_under=None):
    """The link as it airs: the voices (PCM), `tempo` times as fast, over a music `bed` (a
    file, looped) that ducks under them and swells between them, after a `sting` (a
    jingle: a file) if given; exactly `seconds` long if given (else as long as it takes),
    fading out at the end. `bed_at`: where in the bed's file to start (a track from the bed
    library is used from somewhere in its middle). `bed_under`: how loud the bed stays
    under the voices, 0 to 1 of its level between them (None: ducked right down)."""
    if bed is None:
        return encode(ffmpeg, voice_pcm, path, seconds, tempo)
    start = lead_of(ffmpeg, sting)
    sting_len = start + 0.6 if sting is not None else 0.0
    voice_len = length_of(voice_pcm) / tempo
    total = seconds if seconds is not None else start + voice_len + TAIL
    delay = int(start * 1000)
    bed_from = max(0, int((sting_len - 0.8) * 1000)) if sting is not None else 0
    stereo = f"aformat=sample_rates={SAMPLE_RATE}:channel_layouts=stereo"
    speed = f",atempo={tempo:.4f}" if abs(tempo - 1) > 0.005 else ""
    graph = [f"[0:a]{VOICE_CHAIN}{speed},{stereo},adelay={delay}|{delay},apad[v]",
             "[v]asplit[v1][vk]",
             f"[1:a]{stereo},dynaudnorm=f=250:g=15:p=0.7,volume={BED_LEVEL},afade=t=in:d=0.5,"
             f"adelay={bed_from}|{bed_from}[bed]",
             "[bed][vk]sidechaincompress=threshold=0.015:ratio=10:attack=30:release=600"
             f":mix={min(1, max(0, (1 - (bed_under or 0)) / 0.89)):.2f}[duck]"]
    mix = "[duck][v1]"
    inputs = ["-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "pipe:0",
              "-stream_loop", "-1", *(["-ss", f"{bed_at:.2f}"] if bed_at else []),
              "-i", str(bed)]
    if sting is not None:
        inputs += ["-i", str(sting)]
        graph.append(f"[2:a]{stereo}[st]")
        mix += "[st]"
    fade = max(0.0, total - TAIL)
    graph.append(f"{mix}amix=inputs={mix.count('[')}:normalize=0:duration=longest,"
                 f"atrim=0:{total:.3f},afade=t=out:st={fade:.3f}:d={TAIL},{LOUDNESS}")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    run = subprocess.run([ffmpeg, "-v", "error", "-y", *inputs, "-filter_complex",
                          ";".join(graph), "-ar", str(SAMPLE_RATE), "-ac", "2", "-b:a", "192k",
                          "-f", "mp3", str(partial)], input=voice_pcm, capture_output=True,
                         timeout=300)
    if run.returncode:
        partial.unlink(missing_ok=True)
        raise HTTPException(500, "The link couldn't be mixed: "
                            + run.stderr.decode(errors="replace")[-300:])
    partial.replace(path)
    return path


OVER_LEAD, OVER_TAIL = 1.0, 1.4


def talk_over(ffmpeg, voice_pcm, song, path, at, gain=0.0):
    """The hosts talking over a song: the song from `at` seconds in, at its own loudness,
    dipping under the voices (PCM) and coming back up after them. Returns how long it is."""
    total = OVER_LEAD + length_of(voice_pcm) + OVER_TAIL
    delay = int(OVER_LEAD * 1000)
    stereo = f"aformat=sample_rates={SAMPLE_RATE}:channel_layouts=stereo"
    # The song comes down half a second before the first word and back up over a
    # second after the last: a fixed dip (to about a quarter), so it never pumps.
    down, up = OVER_LEAD - 0.5, OVER_LEAD + length_of(voice_pcm)
    dip = (f"volume=eval=frame:volume='1-0.76*clip((t-{down:.3f})/0.5,0,1)"
           f"*clip(({up + 1.0:.3f}-t)/1.0,0,1)'")
    # The apps turn the whole piece down by the song's own gain (`gain` dB, as they do the
    # song), so the voices are raised by as much first and come out at their usual level.
    lift = min(12.0, max(0.0, -gain))
    graph = (f"[0:a]{VOICE_CHAIN},loudnorm=I=-13:TP=-1.5:LRA=9,volume={lift:.2f}dB,"
             f"{stereo},adelay={delay}|{delay},"
             f"apad=whole_dur={total + 1:.3f}[v];[1:a]{stereo},{dip}[s];"
             f"[s][v]amix=inputs=2:normalize=0:duration=first,atrim=0:{total:.3f},"
             "alimiter=limit=0.97:level=false[out]")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    run = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "s16le", "-ar", str(SAMPLE_RATE),
                          "-ac", "1", "-i", "pipe:0", "-ss", f"{at:.3f}", "-t",
                          f"{total + 0.5:.3f}", "-vn", "-i", str(song), "-filter_complex", graph,
                          "-map", "[out]",
                          "-ar", str(SAMPLE_RATE), "-ac", "2", "-b:a", "256k", "-t",
                          f"{total:.3f}", "-f", "mp3", str(partial)],
                         input=voice_pcm, capture_output=True, timeout=120)
    if run.returncode:
        partial.unlink(missing_ok=True)
        raise HTTPException(500, "That couldn't be mixed over the song: "
                            + run.stderr.decode(errors="replace")[-300:])
    partial.replace(path)
    return total


def rest_of(ffmpeg, song, path, at):
    """A song from `at` seconds in to its end, as an MP3 at `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    run = subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{at:.3f}", "-i", str(song),
                          "-vn", "-map_metadata", "-1", "-ar", str(SAMPLE_RATE), "-ac", "2",
                          "-b:a", "256k", "-f", "mp3", str(partial)],
                         capture_output=True, timeout=600)
    if run.returncode:
        partial.unlink(missing_ok=True)
        raise HTTPException(500, "The rest of the song couldn't be read.")
    partial.replace(path)
    return path


def sting_lead(ffmpeg, sting=None):
    """Seconds of music around the voices in a link with a bed: before them (the bed alone,
    or the `sting` a file) and after them."""
    return lead_of(ffmpeg, sting) + TAIL


def lead_of(ffmpeg, sting=None):
    if sting is None:
        return LEAD_IN
    probe = subprocess.run([ffmpeg, "-v", "error", "-i", str(sting), "-f", "s16le", "-ac",
                            "1", "-ar", str(SAMPLE_RATE), "pipe:1"], capture_output=True,
                           timeout=60)
    return max(length_of(probe.stdout) - 0.6, 0.3) if probe.returncode == 0 else LEAD_IN


def banter_example(names):
    """A few lines showing a small language model the form of a lively script: who speaks,
    and punctuation a speech engine can perform."""
    a, b = names[0], names[1]
    c = names[2] if len(names) > 2 else names[0]
    return ("Example of the form only (never reuse its words):\n"
            f"{a}: Oh my gosh, that was SO good! Did you hear that chorus?\n"
            f"{b}: Ha! {a}, you were singing louder than the record!\n"
            f"{c}: {'True. Badly.' if c != a else 'Okay, okay... I was!'}\n"
            f"{a}: Excuse me?! Okay... coming up next, a big one!")


LABEL = r"\**[A-Z][\w'’.-]{0,20}(?: [A-Z][\w'’.-]{0,20})?\**:\s+"


def solo(text):
    """A script written for several hosts ("Zara: … Max: …"), for one voice to read: the
    speaker names taken off, so they aren't read out. Text that doesn't start as a script
    is left as it is."""
    if not re.match(LABEL, text.lstrip()):
        return text
    return re.sub(rf"(?m)(^\s*|(?<=[.!?…\"”])\s+){LABEL}", lambda m: " " if m[1].strip() == ""
                  and m.start() else "", text).strip()


def script_lines(text, names):
    """A script for several hosts ("Name: line" a line) as [(name, line)]; a line without a
    known name is the lead host's (the first name)."""
    out = []
    lookup = {n.lower(): n for n in names if n}
    labels = "|".join(re.escape(n) for n in sorted(lookup, key=len, reverse=True))
    if labels:  # "Zara: hi! Max: ha!" on one line is two lines
        text = re.sub(rf"(?i)(?<!^)\s*\**\b({labels})\**\s*:\s", r"\n\1: ", text)
    for raw in text.splitlines():
        raw = raw.strip().strip("*")
        if not raw:
            continue
        match = re.match(r"^\**\s*([^:*]{1,40}?)\s*\**\s*:\s*(.+)$", raw)
        who = lookup.get(match[1].strip().lower()) if match else None
        line = spoken(match[2] if who else raw)
        if not line:
            continue
        who = who or names[0]
        if out and out[-1][0] == who:
            out[-1] = (who, out[-1][1] + " " + line)
        else:
            out.append((who, line))
    return out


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
        # Every request to ComfyUI, the language model and the web search is written down
        # (dashboard → Settings → Request history).
        self.noted = 0
        self._send = self.http.request
        self.http.request = self._logged
        with self.catalogue.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS fm_requests (id INTEGER PRIMARY KEY, "
                       "at REAL NOT NULL, service TEXT NOT NULL, action TEXT NOT NULL, "
                       "target TEXT NOT NULL, detail TEXT NOT NULL, status INTEGER, "
                       "ms INTEGER NOT NULL, error TEXT NOT NULL)")

    async def close(self):
        await self.http.aclose()

    # ------------------------------------------------------------------ request history

    async def _logged(self, method, url, **arguments):
        started, status, error = time.monotonic(), None, ""
        try:
            response = await self._send(method, url, **arguments)
            status = response.status_code
            return response
        except httpx.HTTPError as failure:
            error = str(failure) or type(failure).__name__
            raise
        except asyncio.CancelledError:
            error = "cancelled"
            raise
        finally:
            try:
                self._note(method, str(url), arguments, status, error,
                           int((time.monotonic() - started) * 1000))
            except Exception:  # the history must never break the request it describes
                logger.exception("request history")

    def _note(self, method, url, arguments, status, error, ms):
        target = url.split("?")[0]
        path = target.split("://")[-1].partition("/")[2]
        # ComfyUI is asked every second whether a job is done: only the job is written down.
        if path.startswith("history/") and not error and (status or 0) < 400:
            return
        body = arguments.get("json") if isinstance(arguments.get("json"), dict) else {}
        params = arguments.get("params") if isinstance(arguments.get("params"), dict) else {}
        settings = self.settings()
        search = settings["search"]

        def at(base):
            return bool(base) and target.startswith(str(base).rstrip("/"))

        if at(settings["comfyui"].get("url")):
            service = "ComfyUI"
            if path.endswith("prompt"):
                nodes = sorted({n.get("class_type", "") for n in (body.get("prompt") or {}).values()
                                if isinstance(n, dict)} - {""})
                action, detail = "Start a job", ", ".join(nodes)
            elif path.endswith("view"):
                action, detail = "Fetch the audio", str(params.get("filename") or "")
            elif "upload" in path:
                action, detail = "Send a clip", ""
            elif path.endswith("object_info"):
                action, detail = "List its models", ""
            elif path.endswith("free"):
                action, detail = "Free its memory", ""
            else:
                action, detail = f"{method} /{path}", ""
        elif at(settings["llm"].get("url")):
            service = "Language model"
            if path.endswith("chat/completions"):
                asked = next((m.get("content", "") for m in reversed(body.get("messages") or [])
                              if m.get("role") == "user"), "")
                action = "Write"
                detail = (f"{body.get('model', '')} · up to {body.get('max_tokens', '?')} tokens"
                          f" · {asked}")
            else:
                action, detail = "List its models", ""
        else:
            service = {"navigator": "Navigator", "searxng": "SearXNG",
                       "brave": "Brave Search"}.get(search.get("provider"), "Web search")
            queries = ((body.get("params") or {}).get("arguments") or {}).get("queries")
            action = "Search the web"
            detail = ", ".join(queries) if queries else str(params.get("q") or "")
        # Reading which models a server has is the dashboard looking, not work asked of it.
        if action == "List its models":
            return
        self.record(service, action, target, " ".join(detail.split())[:400], status, ms, error)

    def record(self, service, action, target, detail, status, ms, error=""):
        with self.catalogue.db() as db:
            db.execute("INSERT INTO fm_requests (at, service, action, target, detail, status, "
                       "ms, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (time.time(), service, action, target, detail, status, ms, error[:300]))
            db.execute("DELETE FROM fm_requests WHERE id <= (SELECT MAX(id) FROM fm_requests) - ?",
                       (REQUESTS_KEPT,))
        self.noted += 1

    def requests(self, service="", limit=200):
        """The latest requests, newest first, and how many each service has had."""
        with self.catalogue.db() as db:
            rows = db.execute(
                "SELECT id, at, service, action, target, detail, status, ms, error "
                "FROM fm_requests WHERE (?='' OR service=?) AND action!='List its models' "
                "ORDER BY id DESC LIMIT ?",
                (service, service, max(1, min(int(limit), 1000)))).fetchall()
            counts = db.execute("SELECT service, COUNT(*), SUM(error<>'' OR status>=400) "
                                "FROM fm_requests GROUP BY service ORDER BY service").fetchall()
        names = ("id", "at", "service", "action", "target", "detail", "status", "ms", "error")
        return {"requests": [dict(zip(names, row)) for row in rows],
                "services": [{"service": c[0], "requests": c[1], "failed": c[2] or 0}
                             for c in counts], "kept": REQUESTS_KEPT}

    def forget_requests(self):
        with self.catalogue.db() as db:
            db.execute("DELETE FROM fm_requests")
        self.noted += 1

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
                                          "ready", "created", "error", "cloned")}

    def default_engine(self):
        """The voice model new voices are made with, as set in the dashboard."""
        engine = self.settings()["comfyui"].get("engine") or "qwen"
        return engine if engine in ENGINES else "qwen"

    def switch_voices(self, engine):
        """Every voice that can speaks with `engine` from now on: those with a reference
        clip (designed or cloned), which Qwen3-TTS and Chatterbox both speak from. How
        many were changed."""
        if engine not in CLONERS:
            raise HTTPException(422, "Voices can be switched between VoxCPM2, Qwen3-TTS "
                                     "and Chatterbox.")
        data, changed = self.settings(), 0
        for voice in data["voices"]:
            if voice.get("reference") and voice.get("engine", "qwen") != engine:
                voice["engine"] = engine
                changed += 1
        self._store(data)
        return changed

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
            raise HTTPException(503, "Set up a language model first (Settings → AI connections).")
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
        stage("Writing the script")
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
        stage(f"Searching the web: {query}"[:120])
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
        raise HTTPException(503, "Set up web search first (Settings → AI connections).")

    # ------------------------------------------------------------------ ComfyUI

    def _comfy(self):
        url = self.settings()["comfyui"]["url"]
        if not url:
            raise HTTPException(503, "Give ComfyUI's address first (Settings → AI connections).")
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

    async def _run(self, graph, every=False, timeout=COMFY_TIMEOUT):
        """Run a ComfyUI graph that saves audio: the bytes of its first file (`every`: of
        all of them, in the order of their save nodes' ids)."""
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
            took = lambda: int((time.monotonic() - started) * 1000)  # noqa: E731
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
                if time.monotonic() - started > timeout:
                    self.record("ComfyUI", "Job gave up", f"{base}/history/{prompt_id}",
                                "", None, took(), "took too long")
                    raise HTTPException(504, "ComfyUI took too long")
        status = entry.get("status") or {}
        if status.get("status_str") == "error":
            message = next((m[1].get("exception_message") for m in status.get("messages", [])
                            if m[0] == "execution_error"), "")
            self.record("ComfyUI", "Job failed", f"{base}/history/{prompt_id}", "", None,
                        took(), message or "unknown error")
            raise HTTPException(502, f"ComfyUI failed: {message or 'unknown error'}"[:300])
        self.record("ComfyUI", "Job finished", f"{base}/history/{prompt_id}", "", 200, took())
        outputs = entry.get("outputs") or {}
        files = [a for node in sorted(outputs) for a in outputs[node].get("audio", [])
                 if a.get("type", "output") == "output"]
        if not files:
            raise HTTPException(502, "ComfyUI saved no audio")
        fetched = []
        for audio in files if every else files[:1]:
            response = await self.http.get(base + "/view", params={
                "filename": audio["filename"], "subfolder": audio.get("subfolder", ""),
                "type": audio.get("type", "output")}, timeout=60)
            if response.status_code >= 400:
                raise HTTPException(502, "ComfyUI's audio couldn't be fetched")
            fetched.append(response.content)
        return fetched if every else fetched[0]

    async def free(self):
        """Unload ComfyUI's models: the music and speech models don't fit the GPU together."""
        try:
            await self.http.post(self._comfy() + "/free", json={
                "unload_models": True, "free_memory": True}, timeout=30)
        except httpx.HTTPError:
            pass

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
                # Always unloaded: it is used once per voice, and left in memory it took
                # the room Chatterbox needs, which then failed on every link.
                "attention": "sdpa", "unload_model_after_generate": True}},
            "2": self._save("1")})

    @staticmethod
    def voice_seed(voice):
        """The seed a voice always speaks with, from its id: the same voice sampled the same
        way on every line and every link (a seed per text made each take a different
        person)."""
        key = str(voice.get("id") or voice.get("reference") or voice.get("name") or "")
        return int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % 2**31

    def _clone(self, load, voice, text, language, unload=None):
        """A Qwen3-TTS VoiceClone node saying `text` from `voice`'s reference (loaded by the
        node `load`), with its own seed and the same sampling every time."""
        return {"class_type": "FB_Qwen3TTSVoiceClone", "inputs": {
            "target_text": text, "model_choice": "1.7B", "device": "auto",
            "precision": "bf16", "language": language, "ref_audio": [load, 0],
            "ref_text": voice.get("text") or "", "x_vector_only": not voice.get("text"),
            "seed": self.voice_seed(voice), **CLONE_SAMPLING, "attention": "sdpa",
            "unload_model_after_generate": self._unload() if unload is None else unload}}

    def _voxcpm(self, text, design="", voice=None, seed=None):
        """A VoxCPM2 graph saying `text`: in a new voice made from `design`, or in `voice`
        (from its reference clip), `design` then steering how it is said."""
        graph = {"2": {"class_type": "VoxCPM_TTS", "inputs": {
            "model_name": "VoxCPM2", "lora_name": "None", "text": text,
            "voice_design": design, "cfg": 2.0, "steps": 10, "normalize_text": True,
            "seed": seed if seed is not None else int(time.time()) % 2**31,
            "force_offload": self._unload(), "device": "cuda", "dtype": "auto"}},
            "3": self._save("2")}
        if voice:
            graph["1"] = {"class_type": "LoadAudio", "inputs": {"audio": voice["reference"]}}
            # From the clip alone. (Given the clip's words as well it carries on from the
            # clip instead, and babbles unless they are exactly what is said in it.)
            graph["4"] = {"class_type": "VoxCPM_VoiceCloning", "inputs": {
                "trim_silence": False, "reference_audio": ["1", 0]}}
            graph["2"]["inputs"]["voice_config"] = ["4", 0]
        return graph

    async def speak(self, voice, text, language="English", style="classic"):
        """`text` in `voice`: the audio ComfyUI made."""
        stage("Speaking it")
        engine = voice.get("engine", "qwen")
        if engine == "voxcpm":
            if not voice.get("reference"):
                raise HTTPException(409, f"The voice \"{voice.get('name')}\" isn't made yet.")
            delivery = "steady, clear and confident" if style == "ad" else STYLES.get(
                style, STYLES["classic"])[2].removeprefix("an ").removeprefix("a ")
            return await self._run(self._voxcpm(text, delivery, voice, self.voice_seed(voice)))
        qwen, code, indic = LANGUAGES.get(language) or LANGUAGES["English"]
        seed = self.voice_seed(voice)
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
        if engine == "chatterbox_turbo":
            if language != "English":
                raise HTTPException(422, "Chatterbox Turbo speaks English only.")
            lively = {"morning": 0.7, "late_night": 0.4, "minimal": 0.35}.get(style, 0.5)
            return await self._run({"1": load, "2": {"class_type": "ChatterboxTTS", "inputs": {
                "model_pack_name": "chatterbox-turbo", "text": text, "max_new_tokens": 1000,
                "flow_cfg_scale": 0.7, "exaggeration": lively, "temperature": 0.8,
                "cfg_weight": 0.5, "repetition_penalty": 1.2, "min_p": 0.05, "top_p": 1.0,
                "seed": seed, "use_watermark": False, "device": "auto", "dtype": "auto",
                "attention_mode": "sdpa", "top_k": 1000, "normalize_loudness": True,
                "num_steps": 10, "cfg_scale": 1.0, "enable_chunking": True,
                "max_chars_per_chunk": 400, "chunk_combination_method": "auto",
                "silence_between_chunks_ms": 100, "audio_prompt": ["1", 0]}},
                "3": self._save("2")})
        # Chatterbox can't say a line shorter than about 21 letters: its node pads one with
        # "hmm" at both ends, which is heard. Such a line is spoken by Qwen3-TTS from the
        # same reference instead (Chatterbox still, with the padding, if that fails).
        if engine == "chatterbox" and qwen and len(text.strip()) < CHATTERBOX_SHORT:
            try:
                return await self._run({"1": load, "2": self._clone("1", voice, text, qwen, True),
                                        "3": self._save("2")})
            except HTTPException as error:
                logger.warning("A short line stays with Chatterbox: %s", error.detail)
        if engine == "chatterbox" or not qwen:
            if not code:
                raise HTTPException(422, f"{language} needs Indic Parler-TTS.")
            lively = {"morning": 0.75, "late_night": 0.4, "minimal": 0.35}.get(style, 0.55)
            # An ad is said to be understood: steadier, and a lower weight, which slows the
            # pace (at 0.75 and 0.45 a deep voice ran at 225 words a minute and slurred).
            weight = 0.3 if style == "ad" else 0.45
            return await self._run({"1": load, "2": {"class_type": "ChatterboxMTLTTS", "inputs": {
                "model_pack_name": "resembleai_default_voice",
                "model_version": "t3_mtl23ls_v3.safetensors", "language": code,
                "text": text, "exaggeration": lively, "temperature": 0.8,
                "cfg_weight": weight, "repetition_penalty": 2.0, "min_p": 0.05, "top_p": 1.0,
                "seed": seed, "use_watermark": False, "device": "auto", "dtype": "auto",
                "attention_mode": "sdpa", "crash_protection_template": "hmm ,, {seg} hmm ,,",
                "audio_prompt": ["1", 0]}}, "3": self._save("2")})
        return await self._run({"1": load, "2": self._clone("1", voice, text, qwen),
                                "3": self._save("2")})

    async def music(self, tags, beds=1, stings=2, seed=None):
        """A station's music, made in one ComfyUI job so the music model loads once (it is
        slow to load): `beds` instrumental beds of BED_SECONDS and `stings` jingle stings of
        STING_SECONDS, as audio bytes ([beds…, stings…]). Kept small and decoded in tiles:
        five pieces in one job once took ComfyUI past 20 GB of memory."""
        stage("Making the music: loading the music model takes a few minutes")
        seed = seed if seed is not None else int(time.time()) % 2**31
        graph = {
            "unet": {"class_type": "UNETLoader", "inputs": {
                "unet_name": "acestep_v1.5_turbo.safetensors", "weight_dtype": "default"}},
            "model": {"class_type": "ModelSamplingAuraFlow", "inputs": {
                "model": ["unet", 0], "shift": 3.0}},
            "clip": {"class_type": "DualCLIPLoader", "inputs": {
                "clip_name1": "qwen_0.6b_ace15.safetensors",
                "clip_name2": "qwen_4b_ace15.safetensors", "type": "ace", "device": "default"}},
            "vae": {"class_type": "VAELoader", "inputs": {"vae_name": "ace_1.5_vae.safetensors"}},
        }
        pieces = ([(f"radio show music bed, instrumental, {tags}, steady groove, no vocals, "
                    "loopable background music for a radio host to talk over", BED_SECONDS)]
                  * beds
                  + [(f"radio station jingle sting, instrumental, {tags}, big bright opening "
                      "hit, rising sweep, short punchy logo melody, ends on a strong final "
                      "chord, no vocals", STING_SECONDS)] * stings)
        for n, (piece_tags, seconds) in enumerate(pieces):
            k = f"{n:02d}"
            graph |= {
                f"t{k}": {"class_type": "TextEncodeAceStepAudio1.5", "inputs": {
                    "clip": ["clip", 0], "tags": piece_tags, "lyrics": "[instrumental]",
                    "seed": seed + n, "bpm": 118, "duration": seconds, "timesignature": "4",
                    "language": "en", "keyscale": "A major", "generate_audio_codes": True,
                    "cfg_scale": 2.0, "temperature": 0.85, "top_p": 0.9, "top_k": 0,
                    "min_p": 0.0}},
                f"z{k}": {"class_type": "ConditioningZeroOut", "inputs": {
                    "conditioning": [f"t{k}", 0]}},
                f"e{k}": {"class_type": "EmptyAceStep1.5LatentAudio", "inputs": {
                    "seconds": seconds, "batch_size": 1}},
                f"k{k}": {"class_type": "KSampler", "inputs": {
                    "model": ["model", 0], "positive": [f"t{k}", 0],
                    "negative": [f"z{k}", 0], "latent_image": [f"e{k}", 0],
                    "seed": seed + n, "steps": 8, "cfg": 1.0, "sampler_name": "euler",
                    "scheduler": "simple", "denoise": 1.0}},
                f"d{k}": {"class_type": "VAEDecodeAudioTiled", "inputs": {
                    "samples": [f"k{k}", 0], "vae": ["vae", 0], "tile_size": 512,
                    "overlap": 64}},
                f"s{k}": {"class_type": "SaveAudio", "inputs": {
                    "audio": [f"d{k}", 0], "filename_prefix": "medu_fm/music"}},
            }
        await self.free()
        try:
            return await self._run(graph, every=True, timeout=MUSIC_TIMEOUT)
        finally:
            await self.free()

    async def dialogue(self, voices, lines, language="English"):
        """Several hosts talking: `lines` [(name, text)], `voices` {name: voice} (Qwen3-TTS
        voices with a reference). Every line is cloned from its host's own reference, with
        that host's seed and the same sampling as anything else the host says, so a host
        sounds like the same person on every line; the lines are joined with short pauses.
        All the lines are one ComfyUI job."""
        stage("Speaking it: the hosts' conversation")
        qwen = (LANGUAGES.get(language) or LANGUAGES["English"])[0]
        if len(voices) == 1 or not qwen or any(
                v.get("engine", "qwen") != "qwen" or not v.get("reference")
                for v in voices.values()):
            # One host, or a voice Qwen3-TTS can't clone: each line on its own.
            clips = [await self.speak(voices[name], text, language) for name, text in lines]
        else:
            graph, loads = {}, {}
            for name, voice in voices.items():
                loads[name] = f"l{len(loads)}"
                graph[loads[name]] = {"class_type": "LoadAudio",
                                      "inputs": {"audio": voice["reference"]}}
            for n, (name, text) in enumerate(lines):
                graph[f"c{n:03d}"] = self._clone(loads[name], voices[name], text, qwen)
                graph[f"s{n:03d}"] = self._save(f"c{n:03d}")  # saves sort in line order
            try:
                clips = await self._run(graph, every=True)
                if len(clips) != len(lines):
                    raise HTTPException(502, "ComfyUI saved the wrong number of lines")
            except HTTPException as error:
                if error.status_code != 502 or "reached" in str(error.detail):
                    raise  # not set up, unreachable or too slow: the dialogue model won't help
                logger.warning("FM: the hosts' lines couldn't be cloned (%s): "
                               "the dialogue model speaks them instead", error.detail)
                return await self._dialogue_take(voices, lines, qwen)
        parts = [await asyncio.to_thread(trimmed, self.ffmpeg, await asyncio.to_thread(
            decode, self.ffmpeg, clip)) for clip in clips]
        return (b"\0\0" * int(SAMPLE_RATE * LINE_GAP)).join(parts)

    async def _dialogue_take(self, voices, lines, qwen):
        """The fallback: the whole script in one Qwen3-TTS dialogue take. It cuts the lines
        at every comma and samples the pieces in batches, so a host can drift between
        pieces; used only when cloning line by line fails."""
        graph, bank = {}, {}
        roles = {name: f"Host{n}" for n, name in enumerate(voices, 1)}
        for n, (name, voice) in enumerate(voices.items(), 1):
            graph[f"l{n}"] = {"class_type": "LoadAudio", "inputs": {"audio": voice["reference"]}}
            graph[f"p{n}"] = {"class_type": "FB_Qwen3TTSVoiceClonePrompt", "inputs": {
                "ref_audio": [f"l{n}", 0], "ref_text": voice.get("text") or "",
                "model_choice": "1.7B", "device": "auto", "precision": "bf16",
                "attention": "sdpa"}}
            bank[f"role_name_{n}"] = roles[name]
            bank[f"prompt_{n}"] = [f"p{n}", 0]
        script = "\n".join(f"{roles[name]}: {text}" for name, text in lines)
        graph |= {
            "bank": {"class_type": "FB_Qwen3TTSRoleBank", "inputs": bank},
            "talk": {"class_type": "FB_Qwen3TTSDialogueInference", "inputs": {
                "script": script, "role_bank": ["bank", 0], "model_choice": "1.7B",
                "device": "auto", "precision": "bf16", "language": qwen,
                "pause_linebreak": 0.15, "period_pause": 0.25, "comma_pause": 0.1,
                "question_pause": 0.3, "hyphen_pause": 0.1, "merge_outputs": True,
                "batch_size": 4, **CLONE_SAMPLING, "attention": "sdpa",
                "seed": self.voice_seed(next(iter(voices.values()))),
                "unload_model_after_generate": self._unload()}},
            "save": self._save("talk")}
        audio = await self._run(graph)
        return await asyncio.to_thread(decode, self.ffmpeg, audio)

    # ------------------------------------------------------------------ voices

    async def make_voice(self, name, description, engine="qwen", language="English",
                         voice_id=None, text=None, cast=""):
        """Design a voice from its description, and keep that take as its reference."""
        if engine not in ENGINES:
            raise HTTPException(422, "Unknown voice model")
        voice = (self.voice(voice_id) if voice_id else None) or {
            "id": uuid.uuid4().hex, "created": int(time.time() * 1000)}
        voice.update(name=name, description=description, engine=engine, language=language,
                     ready=False, error="", cast=cast)
        reference = text or REFERENCE_TEXT
        if engine == "indic_parler":
            voice["text"] = reference
            audio = await self.speak(voice, reference, language)
        else:
            text = reference
            if language != "English":
                try:
                    text = await self.chat(
                        f"Translate into {language}. Reply with the translation only.",
                        reference, max_tokens=300)
                except HTTPException:
                    pass
            # A cast voice's take 11 came out the liveliest in tests: keep it repeatable.
            if engine == "voxcpm":
                audio = await self._run(self._voxcpm(text, description))
            else:
                audio = await self.design(text, description, language, 11 if cast else None)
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

    async def clone_voice(self, name, recording, said="", engine="qwen", language="English"):
        """A voice cloned from a recording of someone speaking (any format FFmpeg reads):
        its first 30 seconds are the voice's reference. `said`: the words spoken in it,
        when known (the clone is closer with them)."""
        if engine not in CLONERS:
            raise HTTPException(422, "That voice model can't clone a recording")
        try:
            pcm = await asyncio.to_thread(decode, self.ffmpeg, recording)
        except HTTPException:
            raise HTTPException(422, "That file couldn't be read as audio") from None
        if length_of(pcm) < 3:
            raise HTTPException(422, "The recording is too short: give 5 to 30 seconds of "
                                     "clear speech")
        pcm = pcm[:CLONE_SECONDS * 2 * SAMPLE_RATE]
        voice = {"id": uuid.uuid4().hex, "created": int(time.time() * 1000), "name": name,
                 "description": "Cloned from a recording", "engine": engine,
                 "language": language, "ready": False, "error": "", "cast": "",
                 "cloned": True, "text": " ".join(said.split())}
        flac = await asyncio.to_thread(subprocess.run, [
            self.ffmpeg, "-v", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-i", "pipe:0", "-f", "flac", "pipe:1"], input=pcm, capture_output=True)
        voice["reference"] = await self._upload(flac.stdout, f"voice-{voice['id']}.flac")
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
                         words=None, recent=()):
        """What the RJ says in a break of `kind`, between the songs `before` (the run that
        just played, oldest first) and the song `after`."""
        seconds = rj.get("seconds", 15)
        words = words or words_for(seconds)
        style = STYLES.get(rj.get("style"), STYLES["classic"])
        where = " ".join(filter(None, [station.get("frequency"), station.get("name")]))
        hosts = [h for h in rj.get("hosts") or [] if h.get("name")]
        brief = (f"The producer's brief for the show (follow it closely):\n{rj['prompt']}"
                 if rj.get("prompt") else "")
        rules = ("A speech engine performs it from the punctuation, so punctuate like a "
                 "script for actors: commas for breaths, exclamation marks for excitement, "
                 "question marks, '...' for a pause; capital letters, every sentence "
                 "finished, numbers and times as words a person says. No stage directions, "
                 "sound effects, emojis, hashtags or lists. Never invent song titles or "
                 "facts.")
        if len(hosts) > 1:
            cast = "; ".join(f"{h['name']}: {h.get('persona') or 'a host'}" for h in hosts)
            names = ", ".join(h["name"] for h in hosts)
            system = (
                f"You write the on-air banter of the hosts of {where}, a music radio "
                f"station. {station.get('description') or ''} Style: {style[1]}\n"
                f"The hosts: {cast}.\n{brief}\n"
                "Running jokes from the brief are for now and then, not every link. "
                f"Write a real FM link for {names}, in {rj.get('language') or 'English'}: "
                f"about {words} words in all ({seconds} seconds), as a quick, lively "
                "conversation: short lines, real back-and-forth, interruptions, reactions "
                "like 'Ha!', 'No way!' or 'Oh come on', teasing, a laugh, each host in "
                "character; the lead host carries the music. One line each per turn, every "
                "line starting with the speaker's name and a colon, like 'Name: words'. "
                f"{rules} Sound like real radio hosts having fun, not an assistant.\n"
                + banter_example([h["name"] for h in hosts]))
        else:
            about = " ".join(filter(None, [
                f"You are {rj.get('name') or 'the RJ'}, the radio jockey on {where}, a music "
                "radio station.", station.get("description"), f"Your style: {style[1]}",
                rj.get("persona"), brief]))
            system = (
                f"{about}\n"
                f"Write exactly what you say on air, in {rj.get('language') or 'English'}: "
                f"spoken words only, about {words} words ({seconds} seconds). {rules} "
                "Sound like a real, excited FM host with energy and personality, not an "
                "announcer or an assistant: react, have fun, talk to the listener.\n"
                "Example of the form only (never reuse its words): Oh my gosh, that was SO "
                "good! Did you hear that chorus? Okay, okay... coming up next, a big one!")
        alone = ([f"On air now: {hosts[0]['name'] if hosts else rj.get('name') or 'the host'}, "
                  "alone. Any other host the brief names is not in today: write for this one "
                  "voice only, as plain speech with no speaker names."] if len(hosts) < 2 else [])
        lines = [*alone, f"This break: {LINK_KINDS[kind][1]}",
                 f"The time when this is heard: {time_words(moment or time.localtime())} "
                 "(say the time only if this break is a time check; a greeting for the "
                 "time of day is fine).",
                 "Just played (oldest first): " + ("; ".join(describe_song(i) for i in before)
                                                   or "nothing yet: the show is starting"),
                 f"Playing next: {describe_song(after)}."]
        if notes:
            lines.append(f"Search results you may use:\n{notes}")
        if recent:
            lines.append("The last links on air (say something new: never repeat their jokes, "
                         "lines or catchphrases, and leave out any running joke they used):\n"
                         + "\n---\n".join(recent))
        text = await self.chat(system, "\n".join(lines), max_tokens=2000)
        if refusal(text):
            raise HTTPException(502, "The language model didn't write the link")
        songs = [i for i in [*before, after] if i]
        names = [station.get("name"), rj.get("name"), *[h["name"] for h in hosts],
                 *[n for i in songs for n in [title_of(i), *(i.get("Artists") or [])]]]
        if len(hosts) > 1:  # tidy each line, keeping who says it
            lines = script_lines(text, [h["name"] for h in hosts])
            return "\n".join([f"{who}: {await self.tidy(line, names)}" for who, line in lines])
        return await self.tidy(solo(text), names)

    async def tidy(self, text, names=()):
        """Text the speech engine can read well: one that is shouting, Title Cased or
        unpunctuated goes back to the language model to be fixed, word for word."""
        def named(out):  # names keep their own capitals, whatever the fixing did
            for name in sorted({n for n in names if n and len(n) > 2}, key=len, reverse=True):
                out = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", lambda m: name, out,
                             flags=re.I)
            return out
        if not untidy(text):
            return named(text)
        try:
            fixed = await self.chat(
                "Fix the capitalisation and punctuation of this text for a speech engine: "
                "normal sentence case (capitals only for sentence starts, names and "
                "brands), full stops, commas, question and exclamation marks. Keep every "
                "word. Reply with the fixed text only.", text, max_tokens=2000)
            if not untidy(fixed) and abs(len(fixed.split()) - len(text.split())) <= 6:
                return named(fixed)
        except HTTPException:
            pass
        return named(sentence_case(text))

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

    async def voices_pcm(self, voice, text, language="English", style="classic", voices=None):
        """`text` spoken (a script for several `voices`, or `voice` alone), as PCM."""
        if voices and len(voices) > 1:
            lines = script_lines(text, list(voices))
            pcm = await self.dialogue(voices, lines, language)
        else:
            audio = await self.speak(voice, solo(text), language, style)
            pcm = await asyncio.to_thread(decode, self.ffmpeg, audio)
        return await asyncio.to_thread(trimmed, self.ffmpeg, pcm)

    async def render(self, voice, text, path, seconds=None, language="English",
                     style="classic", bed=None, sting=None, voices=None, bed_at=0.0,
                     bed_under=None):
        """Speak `text` in `voice` into an MP3 at `path`, over a music `bed` (after a
        `sting`) if given; `voices` {name: voice}: `text` is a script for several hosts
        ("Name: line" a line). With `seconds`, fitted to exactly that long. Returns (how
        long the voices took, whether it was made: it isn't when too long for `seconds`)."""
        pcm = await self.voices_pcm(voice, text, language, style, voices)
        said = length_of(pcm)
        stage("Mixing it with the music" if bed else "Finishing the audio")
        if seconds is None:
            await asyncio.to_thread(produce, self.ffmpeg, pcm, path, None, 1.0, bed, sting,
                                    bed_at, bed_under)
            return said, True
        if bed is None:
            tempo = fit(seconds, said)
        else:  # music fills what the voices don't: never slower, a little faster if long
            room = seconds - (await asyncio.to_thread(sting_lead, self.ffmpeg, sting))
            tempo = 1.0 if said <= room else (said / room if said / room <= TEMPO[1] else None)
        if tempo is None:
            return said, False
        await asyncio.to_thread(produce, self.ffmpeg, pcm, path, seconds, tempo, bed, sting,
                                bed_at, bed_under)
        return said, True

    async def audio_length(self, data):
        return length_of(await asyncio.to_thread(decode, self.ffmpeg, data))
