# MĒDU Server

A Jellyfin gateway for music discovery. Your desktop or mobile player connects to this server's IP and port and signs in with its own Jellyfin account.

It connects to AudioMuse-AI for neural similarity and vibe search, can analyze mounted music files locally for a lightweight acoustic fallback, and builds user-specific mixes without exposing another user's libraries.

```text
Desktop / mobile Jellyfin player
          ↓  http://BACKEND_IP:8097
MĒDU Server ───────────────────→ Jellyfin (login, metadata, playback)
      │                            ↑
      ├── AudioMuse-AI ────────────┘  neural analysis / vibe search
      └── read-only music mount        optional local acoustic analysis
```

## Download

Releases are at [Releases](https://github.com/craftpip/medu-server/releases/latest). The Docker
image is [`ghcr.io/craftpip/medu-server`](https://github.com/craftpip/medu-server/pkgs/container/medu-server)
(`latest` or a version such as `0.2.0`); see [Docker](#docker). Making a release:
[RELEASING.md](RELEASING.md). The apps: [MĒDU desktop](https://github.com/craftpip/medu) (Linux,
Windows, macOS) and [MĒDU for Android](https://github.com/craftpip/medu-android).

## Features

- Jellyfin-compatible HTTP streaming gateway, seeking/range requests and session WebSockets.
- Each player uses its own Jellyfin username and password. Favorites, history, playback and library permissions remain with that user.
- **Smart Instant Mix:** intercepts supported Jellyfin item/track/album/artist mix requests; uses AudioMuse similarity, then the local acoustic baseline, then Jellyfin's original genre mix. The response `X-Medu-Source` identifies the source.
- **Vibe search:** describe a sound and search with AudioMuse's DCLAP model. Shape it with concept steering ("more piano", "less vocals") from the vocabulary AudioMuse validated on your library. Weak matches are dropped (below 75% of the best score, keeping at least 10), and the response sets `weak_match` when nothing fits the words well. Liked and favourite songs, and artists you're into, move up among near-equal matches.
- **Taste pills:** `GET /backend/v1/taste` describes what you're into in words, such as "relaxed jazz", "indie" or an artist. It compares your favourites, most-played, likes and recent listening against a random sample of the music you can see, using AudioMuse's per-song genre and mood scores (Jellyfin genre tags aren't used). Each pill says how to open it: a vibe search (with steering) or similar-to-artist. Without AudioMuse you get artist pills only. Cached for 15 minutes; a like or dislike rebuilds it.
- **Personal suggestions:** seeds from Jellyfin favorites, recent gateway listening, explicit likes and queue additions. Skips are temporary exposure signals; explicit dislikes are excluded.
- Optionally set `REPLACE_AUDIO_SUGGESTIONS=true` to replace Jellyfin's audio Suggestions endpoint with personal mixes.
- **Mix:** an endless queue of similar songs started from a song; a server-side session tracks already played recommendations to avoid repeating them during continuation.
- **MĒDU Radio:** stations that are always on air, like FM radio. An administrator sets them up on the dashboard (Radio stations) from any mix of sounds (AudioMuse vibe search), Jellyfin playlists, artists, genres and albums, and single songs (one song alone plays on a loop); the station plays all of them together, each song once, shuffled or in order, and has a name and an optional dial number. The server keeps every station's clock: whoever tunes in joins the song on air part way through, and everyone hears the same moment. There is no skipping or seeking. `GET /backend/v1/fm` lists the stations a listener can hear with what's on air; a song a listener can't see is left out for them (their device waits for the next one), and a station is shown to them as long as they can see one of the songs it has coming up. A station reads its songs again by itself (every day unless you choose every 6 hours, every week or never), so it follows its playlists and the library and a station from a sound gets other songs with that sound; the song on air always plays to its end, and a source that can't be read (AudioMuse down, a playlist gone) keeps the songs it had while the rest refresh, and is tried again later. It happens when someone asks about the stations, as the administrator who was last on the server since it started. "Read songs again" does it at once.
- **MĒDU Party:** see every device you're playing on and control it from any other, as in Spotify Connect. Built on Jellyfin's own session remote control; the server adds remembered offline devices (last track, queue and position), one-call playback transfer between devices, and "one device at a time": when a device starts playing, your other devices pause. Set `EXCLUSIVE_PLAYBACK=false` to allow several at once.
- Private Jellyfin playlist creation, explicit feedback and a per-user backend-history delete endpoint.
- Dashboard at `/backend/` with status, analysis controls and discovery tools; OpenAPI docs at `/backend/docs`.
- Optional direct-file, incremental CPU acoustic analysis using FFmpeg. This is a spectral/chroma baseline, **not** a neural model and **not** text-to-music search.
- User-visible items are hydrated from Jellyfin using the requesting user's credentials. The indexing account and AudioMuse's catalogue are never a user's authorization boundary.

## Quick start: Python

Python 3.11+, and FFmpeg on `PATH` if using direct-file analysis:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
```

Edit `.env`:

```dotenv
JELLYFIN_URL=http://YOUR_JELLYFIN_IP:8096
JELLYFIN_USERNAME=YOUR_INDEXING_USERNAME
JELLYFIN_PASSWORD=YOUR_INDEXING_PASSWORD
DATABASE_PATH=data/catalogue.sqlite3
```

The indexing account needs access to the music libraries to be analyzed; it doesn't need administrator privileges. It is not used to answer a player's requests. Indexing credentials are optional if you only want the Jellyfin gateway.

Start **one process**:

```bash
python -m medu_server serve --host 0.0.0.0 --port 8097
```

Open `http://YOUR_BACKEND_IP:8097/backend/` for the dashboard. In a desktop or mobile player's Jellyfin server field enter:

```text
http://YOUR_BACKEND_IP:8097
```

The dashboard signs in through Jellyfin; administrator accounts see server controls. It keeps the Jellyfin access token in `sessionStorage`, so it survives a page refresh but not closing the tab; the password is never stored.

Check configuration without printing secrets:

```bash
python -m medu_server doctor
python -m medu_server doctor --live
```

`--live` checks the Jellyfin public endpoint and, when configured, AudioMuse's model endpoint. It does not verify user login, audio quality or library access.

## AudioMuse-AI: neural recommendations

You need a **separate AudioMuse-AI deployment**. It provides the actual neural models and workers; this gateway is not bundling or reimplementing them.

1. Configure AudioMuse-AI with your Jellyfin server in its setup wizard. Enable the models you want, including CLAP for text-to-music search. Start analysis and wait for the indexes to become available.
2. Create/set an AudioMuse machine API token in its setup wizard. Keep AudioMuse's API private: the token may have administrative privileges.
3. Add the **core AudioMuse URL**, API token and matching media-server name to `.env`:

   ```dotenv
   AUDIOMUSE_URL=http://YOUR_AUDIOMUSE_IP:8000
   AUDIOMUSE_TOKEN=YOUR_AUDIOMUSE_API_TOKEN
   AUDIOMUSE_SERVER=YOUR_SERVER_NAME_IN_AUDIOMUSE
   ```

4. Restart the backend. Sign into `/backend/` with a Jellyfin admin account to see provider status and launch AudioMuse analysis. AudioMuse's own UI gives full setup, scheduling and job details.
5. Point your players at the backend. Track Instant Mix will use AudioMuse when analyzed results are available. If AudioMuse is unavailable or lacks the seed, the backend tries local analysis and then Jellyfin.

`AUDIOMUSE_SERVER` selects the matching AudioMuse media server. It is particularly important when AudioMuse has multiple servers: returned IDs must belong to this Jellyfin instance. AudioMuse's documented core worker downloads audio from the media server; the direct-file mount below belongs to MĒDU's **separate local fallback**.

The neural provider uses AudioMuse's documented `/api/similar_tracks`, `/api/clap/search`, `/api/models` and `/api/analysis/start` routes. Compatibility still needs a live test against the particular AudioMuse version you deploy.

## Direct files: optional local acoustic fallback

This reads the paths returned by Jellyfin through an explicitly configured read-only mount. It stores only feature vectors and file signatures in SQLite. It doesn't modify music files.

For example, if Jellyfin sees `/srv/music/Artist/...` and this backend sees the same files at `/music/Artist/...`:

```dotenv
MUSIC_PATH_MAP={"/srv/music":"/music"}
FFMPEG_PATH=ffmpeg
```

Start a **catalogue sync** in the dashboard. By default, local analysis starts automatically after a successful sync when the mapping and FFmpeg are available. Set `ACOUSTIC_AUTO_ANALYSIS=false` to run it manually using **Analyze local files**. Analysis uses three bounded excerpts where available, tracks file size/mtime and skips unchanged files on future runs. Corrupt, missing or inaccessible files are counted as failures. It can take significant CPU and disk time.

If AudioMuse is also configured, it has priority. Vibe search requires AudioMuse CLAP; the local fallback supports **track-to-track acoustic matching only**. Always keep the backend's media directory read-only. In Docker use `compose.music.yaml` below.

## Docker

Every release is published as a Docker image: **`ghcr.io/craftpip/medu-server`**, tagged with the
version (`0.2.0`) and `latest`. It's public, so no login is needed.

```bash
curl -O https://raw.githubusercontent.com/craftpip/medu-server/main/.env.example
mv .env.example .env
# Edit JELLYFIN_URL and the indexing account first
docker run -d --name medu-server --restart unless-stopped \
  -p 8097:8097 --env-file .env -v medu-catalogue:/data \
  ghcr.io/craftpip/medu-server:latest
```

To update: `docker pull ghcr.io/craftpip/medu-server:latest`, then remove and start the container
again with the same command. Your data stays in the `medu-catalogue` volume.

Or build it from source with Compose:

```bash
cp .env.example .env
# Edit JELLYFIN_URL and indexing account first
docker compose up --build -d
```

The named `catalogue` volume stores SQLite data. The image includes FFmpeg and runs as a non-root user. The Jellyfin address must be reachable **from the container**: `localhost` inside it is not your host.

For a read-only shared music directory, add to `.env`:

```dotenv
MUSIC_DIRECTORY=/actual/host/music
MUSIC_PATH_MAP={"/path/seen/by/jellyfin":"/music"}
```

Then:

```bash
docker compose -f compose.yaml -f compose.music.yaml up --build -d
```

### Optional AudioMuse stack

The optional Compose file follows AudioMuse's documented PostgreSQL + Flask + worker layout. It downloads large third-party images/models; first startup can take time. Set a strong `POSTGRES_PASSWORD` and pin `AUDIOMUSE_IMAGE` to a tested AudioMuse release in `.env`.

```bash
docker compose -f compose.yaml -f compose.audiomuse.yaml up --build -d
```

AudioMuse is bound to `127.0.0.1:8000` by default. Open `http://127.0.0.1:8000` **on the Docker host**, or use SSH tunneling to reach its setup wizard. Configure its Jellyfin connection, API token, CLAP and media server name there. Put the **same token** in this backend's `AUDIOMUSE_TOKEN`, set `AUDIOMUSE_SERVER`, then restart the backend:

```bash
docker compose -f compose.yaml -f compose.audiomuse.yaml up -d --force-recreate backend
```

The Compose override sets `AUDIOMUSE_URL=http://audiomuse:8000` inside the backend container. Don't use it if connecting to an existing external AudioMuse server; use base Compose with `AUDIOMUSE_URL` in `.env` instead.

### NVIDIA worker

For an NVIDIA host with a compatible driver and NVIDIA Container Toolkit, add `compose.gpu.yaml` last. Only the AudioMuse worker gets the GPU; the API serves from CPU. Set `AUDIOMUSE_GPU_IMAGE` to a **verified matching NVIDIA image tag** for the pinned AudioMuse version before running:

```bash
docker compose -f compose.yaml -f compose.audiomuse.yaml -f compose.gpu.yaml up -d
```

The default GPU image value is `ghcr.io/neptunehub/audiomuse-ai:latest-nvidia`; verify the tag exists for the chosen release. AudioMuse recommends 8 GB VRAM; a smaller NVIDIA card may fall back to CPU on out-of-memory. We have not measured your GTX 1660. Set `PER_SONG_MODEL_RELOAD=true` and keep GPU clustering off initially, as this override does. The local acoustic fallback stays CPU-only.

## API examples

All user features require the **current user's Jellyfin access token**, passed as `Authorization: MediaBrowser Token="…"` (or `X-Emby-Token` if your Jellyfin still allows legacy authorization; newer servers reject it). These examples use a shell environment variable; don't paste tokens into project files.

```bash
# Health and configured capabilities
curl http://localhost:8097/backend/v1/health
curl http://localhost:8097/backend/v1/capabilities

# Audio similarity and natural-language search
curl -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" \
  'http://localhost:8097/backend/v1/tracks/TRACK_ID/similar?limit=20'
curl -X POST -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" -H 'Content-Type: application/json' \
  -d '{"query":"warm acoustic music for a quiet evening","limit":20}' \
  http://localhost:8097/backend/v1/search/vibe
# Steering: terms come from /v1/search/vibe/options (concepts + suggested queries)
curl -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" http://localhost:8097/backend/v1/search/vibe/options
curl -X POST -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" -H 'Content-Type: application/json' \
  -d '{"query":"calm evening","steering":[{"term":"piano","direction":"more"},{"term":"female vocals","direction":"less"}]}' \
  http://localhost:8097/backend/v1/search/vibe

# What you're into, as clickable pills
curl -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" http://localhost:8097/backend/v1/taste

# Personal suggestions and explicit feedback
curl -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" \
  http://localhost:8097/backend/v1/recommendations/home
curl -X POST -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" -H 'Content-Type: application/json' \
  -d '{"item_id":"TRACK_ID","rating":"like"}' \
  http://localhost:8097/backend/v1/feedback
```

Start a mix (the API calls it a radio session), then use the returned `session_id` for batches:

```bash
curl -X POST -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" -H 'Content-Type: application/json' \
  -d '{"seed_id":"TRACK_ID"}' http://localhost:8097/backend/v1/radio/sessions
curl -X POST -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" \
  'http://localhost:8097/backend/v1/radio/sessions/SESSION_ID/next?limit=20'
```

Devices (MĒDU Party). Clients identify themselves by the `DeviceId` in their `MediaBrowser` authorization header; to be controllable they must post `/Sessions/Capabilities/Full` and keep Jellyfin's `/socket` open:

```bash
# Your devices: what each is playing, or what it last played if offline
curl -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" http://localhost:8097/backend/v1/devices
# Move the music to another device (from whatever is playing; or pass "from")
curl -X POST -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" -H 'Content-Type: application/json' \
  -d '{"to":"DEVICE_ID"}' http://localhost:8097/backend/v1/devices/transfer
# Control a device: play_pause, pause, resume, next, previous, stop, seek, volume,
# mute, unmute, toggle_mute, play, play_next, play_last
curl -X POST -H "Authorization: MediaBrowser Token=\"$JELLYFIN_TOKEN\"" -H 'Content-Type: application/json' \
  -d '{"device_id":"DEVICE_ID","action":"seek","position_seconds":42}' \
  http://localhost:8097/backend/v1/devices/command
```

Responses contain user-visible Jellyfin item DTOs, a request ID, source and reason. Candidate counts can be smaller than requested when visibility, dislikes, duplicates or library restrictions remove tracks. A mix has a bounded candidate pool and can exhaust; it doesn't promise infinite or seamless automatic queue filling in unmodified players.

Administrator endpoints require a Jellyfin administrator **user token**, validated using `/Users/Me`:

```bash
curl -H "Authorization: MediaBrowser Token=\"$JELLYFIN_ADMIN_TOKEN\"" \
  http://localhost:8097/backend/v1/admin/status
curl -X POST -H "Authorization: MediaBrowser Token=\"$JELLYFIN_ADMIN_TOKEN\"" \
  http://localhost:8097/backend/v1/admin/catalogue/sync
```

See `/backend/docs` for all request/response schemas, including events, playlist creation, analysis and cancellation. `GET /backend/v1/ready` checks Jellyfin connectivity; health only checks the backend process.

## Privacy and security

- `.env`, SQLite data and analysis results are excluded from git and Docker build context. Keep filesystem permissions on these files restricted. Keep backups private: the catalogue can contain local paths and the event database contains listening history.
- Use HTTPS for traffic across untrusted networks. Configure a reverse proxy for HTTP **and WebSockets**; make sure its public scheme/host are passed correctly. Configure Jellyfin's public/published address to this gateway if it emits absolute URLs. Jellyfin's IP-based local/remote policies see the gateway's address unless its trusted-proxy/network configuration and forwarded client addresses are explicitly handled; this gateway strips client-supplied forwarding headers and does not currently forward the original client IP. Test remote-access and IP-based restrictions before exposing it outside your LAN.
- Uvicorn access logs are disabled because Jellyfin stream/WebSocket URLs can contain user tokens. Don't log full URLs, authorization headers or request bodies in a reverse proxy.
- AudioMuse uses its own API token and privileged global catalogue. Bind it to localhost/private networking, not the public internet. The backend passes only track IDs and queries to AudioMuse, then fetches user-authorized item DTOs from Jellyfin.
- Playback history only includes reports passing through this gateway while it runs; existing Jellyfin play counts cannot reconstruct detailed history. Explicit `POST /backend/v1/events` accepts an idempotent client event ID. Delete your local backend history, feedback, playlist activity and remembered device state with `DELETE /backend/v1/me/history`; Jellyfin's own history is unaffected.
- Playlist activity (the apps' "Recently Played Playlists" and "Recently Updated Playlists" Home shelves) syncs across a user's devices through `GET /backend/v1/playlists/activity` and `POST /backend/v1/playlists/activity` with `{"activity": {playlist_id: {"last_played": ms, "last_updated": ms, "etag": "..."}}}` (one entry or a batch of up to 500). Times only move forward, so an older device never overwrites a newer value; the newest 500 playlists per user are kept. Both return the merged activity.
- Admin/browser requests require explicit Jellyfin authentication headers; cross-origin state-changing requests are rejected. The dashboard never stores passwords; the session token lives in `sessionStorage` and is cleared on sign-out or when the tab closes.

## Tests and current limits

```bash
pytest -q
ruff check .
python -m pip check
```

Tests include simulated multi-user Jellyfin/AudioMuse calls, permissions and fallbacks, actual FFmpeg audio extraction, incremental scans, streaming/range requests, and a real local WebSocket bridge. `tests/demo.py` is a **fake test fixture**, not a deployment server.

- Run one Uvicorn process. SQLite scheduling and mix session locks are single-process; multi-instance deployment needs shared coordination first.
- AudioMuse and direct-file indexes need their initial analysis before they can provide relevant candidates. A partial or very small candidate pool can produce short mix batches.
- AudioMuse does not automatically see the backend's read-only mount. Configure AudioMuse's media-server connection separately.
- Playlist generation and mix previews work in the dashboard. Existing players can use smart Instant Mix without modification; they won't automatically gain the new dashboard or endless mix refill.
- LAN UDP discovery is not proxied. Add the backend address manually to clients. Jellyfin-generated absolute URLs in JSON are not rewritten.
- Only audio suggestions and supported item/song/album/artist Instant Mix routes are intercepted. Other Jellyfin API behavior passes through unchanged.
- The backend has not yet been tested against your actual Jellyfin, AudioMuse, GPU, reverse proxy or desktop/mobile players. See [plans/backend-foundation.md](plans/backend-foundation.md) for verification status and next steps.

## References

- [AudioMuse-AI](https://github.com/NeptuneHub/AudioMuse-AI) and its [GPU deployment notes](https://github.com/NeptuneHub/AudioMuse-AI/blob/main/docs/GPU.md).
- [Music-intelligence research](../medu/docs/MUSIC-INTELLIGENCE-RESEARCH.md) in the MĒDU desktop repository (`medu`).

## Licence

MĒDU is free software: you can redistribute it and/or modify it under the terms of the
GNU General Public License, version 3 or (at your option) any later version. See `LICENSE`.
