# MĒDU FM: a radio jockey

**What's needed:** an FM station can have a radio jockey (RJ) who talks between songs, as on
real FM: back-announces the song that just played, introduces the next one, says the station
name and frequency, greets the time of day, and now and then says something about the artist.
And ad breaks, with ads the administrator sets up: written, uploaded, or written from a web
search. Everyone tuned in hears the same link or ad at the same moment, like the songs.

**Which app:** the server only. Links reach the apps as ordinary tracks (see *Playout*), so
desktop and Android play them without changes.

## How it works

### Playout
- A station with an RJ gets a **break** after every *n* songs (set per station, 1 to 6).
- A break is a fixed slot in the playout log (`fm_log`), planned like a song when the log is
  extended, with its own id (32 hex characters, like a Jellyfin id) and a fixed length (set
  per station: about 10, 15, 20 or 30 seconds).
- The log is planned four songs ahead, so a break is planned many minutes before it airs. As
  soon as it is planned, the server writes the link and has it spoken, in the background.
- The spoken audio is fitted to the slot exactly with FFmpeg (a little faster or slower, at
  most ±15%, then silence to the end), so the station clock never drifts.
- A link that isn't ready when it airs plays the station's ident instead (made once when the
  voice is set up), fitted the same way; failing that, a short silence.
- Nobody listening: nothing is planned, so nothing is generated. No GPU time is wasted.

### Reaching the apps
- `GET /v1/fm` and `/v1/fm/{id}` list a break like a song: an `Audio` item named after the
  RJ, artist the station, with its length.
- The gateway answers `/Audio/{id}/universal`, `/Audio/{id}/stream`, `/Items/{id}/Images/…`
  and playback reports for break ids itself; everything else still goes to Jellyfin.
  Breaks are never recorded as listening history.

### What the RJ says: the kinds of link
Each station picks the kinds of link its RJ does (any number); each break is one of them,
chosen at random but not the same kind twice running when there's a choice.

| Kind | Example |
| --- | --- |
| **That was** (back-announce) | "That was *Blinding Lights* by The Weeknd." |
| **Coming up** | "Next up, something smooth from Norah Jones: *Come Away With Me*." |
| **That was and coming up** (the classic link) | "That was The Weeknd… and coming up, Norah Jones." |
| **Back-to-back** (after a run of songs) | "Three in a row there: Adele, Coldplay and Sia." |
| **Station ID** | "You're locked in to 98.3, Midnight FM." |
| **Time check** | "Twenty to ten on a Sunday night, here on Midnight FM." |
| **Artist story** (needs a language model; uses a web search if set up) | "Norah Jones recorded that album in just…" |
| **Dedication / mood** | "This one's for everyone still up working tonight…" |

Every link also ends or begins with the station's name now and then, as real RJs do.

**Style** (per station): *Morning show* (bright, quick), *Late night* (slow, warm),
*Classic* (plain, friendly), *Minimal* (just the names). It sets the templates, the language
model's instructions and the voice's delivery.

### Ads and news: each station its own
- **Every station has its own ads and news spots** (dashboard → a station's card → Ads &
  news), written in the station's style: the writer is given the station's name, its show
  prompt and how its ads sound (`ads.style`), and they are spoken in the station's ad voice
  (else the RJ's). Deleting a station deletes its ads.
- Each spot is **an ad** or **news**, made from:
  - **AI, from a prompt**: the prompt says what it is and how it sounds (serious, a roast,
    a parody product…). With **from the web**, the web is searched first (Navigator, SearXNG
    or Brave), for its **keywords** in turn (or a search the AI picks from the prompt), and
    the spot is written from what it finds. A new one is made every *n* hours from the latest
    results; the newest *n* stay in rotation.
  - **Written**: spoken as typed (optionally polished by the AI).
  - **Uploaded**: an audio file, played as is.
- Per station: ads on or off, an ad break after every *n* songs, spots per break. A break
  plays the newest take of each spot not heard lately.
- Spots don't depend on the songs around them, so each take is made ahead and airs at its
  real length, no fitting. A spot cut off half-made (the server restarted) is made again.
- The older shared ad library (`/v1/admin/fm/ads`) still works; a station plays the ones it
  lists in `ads.ids`.

### Writing the links
- **Built-in lines** (always available): templates that use the songs before and after, the
  station's name and frequency, and the time of day.
- **A language model** (optional): any OpenAI-compatible server (llama.cpp `llama-server`,
  Ollama, …), given the station, its description, the RJ's name and persona, the songs either
  side and the slot length, and asked for that many words. Falls back to the built-in lines
  if it fails or is slow.

### The voice: ComfyUI
The server talks to ComfyUI over its API (`/object_info`, `/prompt`, `/history`, `/view`,
`/upload/image`). The dashboard lists which speech models that ComfyUI has loaded.

Models found on the ComfyUI it was built against (2026-12-07):

| Model | Node | Good for an RJ? |
| --- | --- | --- |
| Qwen3-TTS 1.7B VoiceDesign | `FB_Qwen3TTSVoiceDesign` | Makes a voice from a written description ("warm, upbeat FM host…"). The voice changes a little between takes. |
| Qwen3-TTS 1.7B Base (clone) | `FB_Qwen3TTSVoiceClone` | Speaks any text in the voice of a reference clip: the same voice every time. |
| Chatterbox Multilingual V3 | `ChatterboxMTLTTS` | 23 languages, has an "exaggeration" knob for lively delivery, clones from a clip. |
| Indic Parler-TTS | `IndicParlerTTS` | Hindi and 20 other Indian languages, steered by a description. |
| Seed-VC | `SeedVCRun` | Voice conversion only, not text to speech. |

**Pick: Qwen3-TTS, design once then clone.** The RJ's voice is *designed* once from a
description with VoiceDesign (that take is the RJ's reference clip), and every link is then
spoken with the 1.7B clone model from that clip and its text, so the RJ sounds like the same
person all day. Chatterbox (with the same reference) is the fallback for languages Qwen3-TTS
doesn't speak; Indic Parler for Indian languages.

### Settings (dashboard → FM stations → Radio jockey)
- ComfyUI address, with a **Check** that lists the speech models it has and which are ready.
- Voice model (the recommended one preselected), language.
- RJ voice: a description, **Create voice** (VoiceDesign), **Play**; or upload a clip.
- Writing: built-in lines, or a language model's address and model name.
- **Hear a link**: a sample link for a station, written and spoken now.

- Ad voice: as the RJ voice.
- Web search: SearXNG address or Brave Search key.

Per station (in the station form): RJ on or off, the RJ's name, style, persona (a line about
how they talk), the kinds of link, a link after every *n* songs, how long a link is; ads on or
off, an ad break after every *n* songs, ads per break, which ads.

### The schedule (dashboard → a station → Schedule)
A station with an RJ or ads is planned at least an hour ahead, so its rundown is what will
really air: each run of songs back to back, each RJ link (its kind, whether it is written and
spoken yet, its words), each ad break and which ads, with their times. Links and ads can be
played from there. `GET /v1/admin/fm/{id}/rundown`.

Breaks keep the length they were planned with: the apps hold the start times they were first
given, so a break that changed length later would knock listeners off the station's clock.
A link that comes out too long or too short is written again nearer the length (up to three
times), then fitted.

### Hosts, music and jingles
- A station has a lead RJ and up to two **co-hosts**, each with a name, a voice and a
  persona. Links are then written as a conversation and spoken in their voices
  (Qwen3-TTS dialogue). A cast of ready-made RJ voices can be added in one click.
- Hosts and ads talk **over music**, which ducks under the voice; a **jingle** (the
  station's name shouted over a sting) opens some links. Voices go through a compressor and
  EQ and everything is brought to −14 LUFS, as loud as the songs.
- **Talk-over music** (dashboard → FM stations → Talk-over music): a bed library on the
  server, `fm_audio/beds/<mood>/`. Music is brought in from Jellyfin (a whole library,
  playlists, artists, albums, genres, songs; a random lot up to a limit), converted to MP3,
  or uploaded; tracks can be heard, moved between moods and removed. A station picks a mood;
  each link and ad plays over a random stretch of a random track. Use music you may
  broadcast (royalty-free or your own). A station can instead have its music generated
  (ACE-Step), which is slow.
- A link that isn't ready when it airs plays a jingle and music, never silence.

### The studio (dashboard → a station → Studio)
The schedule, run by hand:
- **Skip** the item on air; **remove** an upcoming entry or move it **earlier/later**.
- **Play next** or **now**: one of the station's ads or news spots, a jingle, any song from
  Jellyfin, or **words for the hosts to say** (spoken as written, "Name: line" for several
  hosts, over the station's music; spoken first, then scheduled).
- The rest of the schedule moves up or down to stay back to back. Links whose songs changed
  are written again when there is time.
- **Everyone tuned in follows:** each device that reports the station is sent a tune
  request (the same one that moves a station between devices), so it reads the new schedule
  within a couple of seconds. The studio shows how many devices are listening.
- `POST /v1/admin/fm/{id}/studio` `{action: skip|remove|move|play, …}` returns the rundown.

### More ways to choose a station's songs: "sounds like"
Besides a sound from words, a station can play songs that **sound like** chosen songs,
playlists, artists, albums or genres (`type` "like", `of`, `ids`, `size`, `include`). Up to
eight of their songs, a new random lot each time the songs are read, are each asked for
similar songs (AudioMuse, else MĒDU's own audio analysis, else Jellyfin's instant mix); songs
similar to more of them come first. With `include`, the picks' own songs are mixed in.

## Steps
1. ✅ `rj.py`: settings, ComfyUI (models, graphs, upload, fetch), voices (design, clone),
   writing (OpenAI-compatible), web search (SearXNG, Brave), FFmpeg fitting.
2. ✅ `breaks.py` + `fm.py`: RJ and ads settings per station, breaks in the playout log,
   links made in the background (only while listened to, about 20 minutes ahead), the ad
   library, an hour-ahead plan, the rundown.
3. ✅ Gateway: break audio, no pictures, playback reports stop at the server.
4. ✅ Ads: written, polished, from a web search (searched again every *n* days), uploaded.
5. ✅ Dashboard: AI & voices, Ads, RJ and ad breaks in the station form, Schedule,
   Hear the RJ, "Sounds like" sources.
6. ✅ Tried for real against a real ComfyUI (Qwen3-TTS design + clone) and a local
   llama.cpp model: links written by the model, spoken, fitted to 15 s with at most ~2 s
   of quiet at the end; a polished ad.
7. ✅ Each station's own ads and news, in its style; spots from web keywords, made again
   every few hours, the newest kept in rotation; the AI's text tidied before it is spoken.
8. ✅ Co-hosts, talk-over music from a bed library, jingles, radio voice processing.
9. ✅ The studio: skip, remove, move, play an ad, jingle, song or your own words, live; the
   bed library brought in from Jellyfin or uploaded.
10. Next: shows by time of day (a morning show and a late-night show on one station, each
   with its own RJ, style and songs); listening in the apps.

## Backend
Status: built (server only). Endpoints: `GET/PUT /v1/admin/fm/ai`,
`POST /v1/admin/fm/ai/check`, `POST/PUT/DELETE /v1/admin/fm/voices[/{id}]`,
`GET /v1/admin/fm/voices/{id}/audio`, `POST /v1/admin/fm/{id}/sample`,
`GET /v1/admin/fm/{id}/rundown`, `GET/POST/PUT/DELETE /v1/admin/fm/ads[/{id}]`,
`POST /v1/admin/fm/ads/{id}/make`, `GET/POST /v1/admin/fm/ads/{id}/audio`; a station's
own: `GET/POST /v1/admin/fm/{id}/ads`, `PUT/DELETE /v1/admin/fm/{id}/ads/{ad}`,
`POST …/{ad}/make`, `GET …/{ad}/audio?take=n`, `POST …/{ad}/audio`; `POST /v1/admin/fm/{id}/studio`; `GET/POST /v1/admin/fm/{id}/music`;
`GET /v1/admin/fm/beds`, `POST/DELETE /v1/admin/fm/beds/import`,
`POST/DELETE /v1/admin/fm/beds/{mood}`, `GET/PUT/DELETE /v1/admin/fm/beds/{mood}/{name}`;
stations take `rj` and `ads`, and sources of `type` "like".
