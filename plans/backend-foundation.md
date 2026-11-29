# Jellyfin gateway and music intelligence backend

## Status

Implementation and local verification complete. Live deployment configuration and real-server verification remain pending. Project: `../medu-server`.

## Decisions

- Existing desktop/mobile players connect to this backend's IP and port as a Jellyfin server.
- Each player signs in with its own Jellyfin account. Preserve user permissions, favorites and history.
- A separately configured Jellyfin username/password is used only by server-side catalogue indexing.
- Keep the desktop/mobile projects untouched.
- Python/FastAPI, streaming HTTP proxy, WebSocket bridge, SQLite catalogue and durable job status initially.
- AudioMuse-AI is the primary neural analysis provider. Verified core routes: `GET /api/similar_tracks`, `POST /api/clap/search`, `POST /api/analysis/start`, `GET /api/models`; Bearer API_TOKEN authentication; `server` selects the Jellyfin mapping in multi-server deployments.
- Add an optional direct-file acoustic baseline using FFmpeg/NumPy, explicitly labeled acoustic (not neural AI), for a usable local fallback without AudioMuse.
- Credentials come from an ignored `.env` file/environment. Never put real credentials in this plan.

## Ordered work

- [x] Create project, configuration, package metadata and setup docs.
- [x] Implement HTTP streaming gateway, per-user login passthrough and WebSocket bridge.
- [x] Add protected backend administration endpoints and service-account catalogue synchronization.
- [x] Add meaningful tests for streaming/header isolation, upstream failures, authorization and catalogue persistence.
- [x] Run tests/checks and record results.
- [ ] Configure the actual upstream and indexing account, then verify with real Jellyfin players.
- [x] Connect AudioMuse-AI and intercept compatible Jellyfin Instant Mix routes with user-scoped hydration and fallback.
- [x] Add direct-file path mapping and incremental acoustic analysis.
- [x] Add personalized recommendations, feedback/events, persistent radio sessions, playlist creation.
- [x] Add backend dashboard with login, status, analysis controls, search and radio preview.
- [x] Complete CPU/GPU optional deployment, API documentation and local integration tests.

## Current API findings

- AudioMuse source/docs checked on 17 November 2026: `app_ivf.py`, `app_clap_search.py`, `app_analysis.py`, `docs/AUTH.md`, upstream Compose.
- AudioMuse result IDs are scoped/translated by `server`; always hydrate through the requesting Jellyfin user before exposing metadata.
- Analysis trigger uses AudioMuse's configured media servers, not credentials supplied per request. Its standard worker downloads from Jellyfin; our direct-file baseline is separate.
- Navigator timed out fetching the current API files; ordinary web fetch succeeded as fallback.

## Current verification checkpoint

- Expanded suite: 37 passed, including actual FFmpeg extraction from a generated WAV and a real local WebSocket round trip.
- Navigator browser exercised the isolated mocked dashboard: sign-in, administrator status, vibe results and radio creation succeeded.
- Responsive browser checks: no horizontal overflow at 1440px or 390px.
- The UI test uses `tests/demo.py` with fake accounts and synthetic catalogue data; it is not real Jellyfin or real AudioMuse validation and is excluded from the installed application package.
- Latest suite: 46 passed; Ruff, JavaScript syntax and pip dependency checks passed. Includes actual FFmpeg sample extraction, automatic-analysis callback, atomic snapshot failure, stale file detection, permissions, private playlists, radio isolation, playback capture and real local WebSocket traffic.
- Docker build `medu-server:local-test` succeeded on Linux ARM64. Container smoke tested non-root uid 10001, FFmpeg, packaged dashboard, health/readiness and mocked Jellyfin connectivity. The full optional stack and NVIDIA runtime have not been started/tested.
- All four Compose overlays passed `docker compose config --quiet` with temporary test values. The AudioMuse `latest-nvidia` image manifest exists for Linux AMD64; no GPU model/runtime tested.
- Navigator UI fixture stopped after successful browser tests. No live user credentials were supplied.

## Verification

- `.venv/bin/pytest -q`: 46 passed, covering gateway, intelligence, direct-file analysis and failure isolation.
- `.venv/bin/ruff check .`: passed.
- `.venv/bin/python -m pip check`: passed.
- Docker image and Compose configuration verified as described above.
- Live verification later: configure local `.env`, sign in from a Jellyfin client, browse, stream/seek, report playback, and test session WebSockets.
- Confirm a restricted user cannot gain the indexing account's visibility.

## Files and restart instructions

- `medu_server/app.py`: app lifecycle, capabilities and protected admin API.
- `medu_server/proxy.py`: fixed-upstream HTTP stream and WebSocket forwarding.
- `medu_server/catalogue.py`: independent service-account login, paginated inventory, SQLite run status.
- `medu_server/config.py`, `.env.example`: environment configuration.
- `tests/test_gateway.py`: HTTP mock and real WebSocket tests.
- `README.md`, `Dockerfile`, `compose.yaml`: local/container setup on port 8097.
- Local virtual environment is installed at `.venv`.

```bash
source .venv/bin/activate
cp .env.example .env
# Edit .env with actual deployment values, then:
uvicorn medu_server.app:create_app --factory --host 0.0.0.0 --port 8097 --no-access-log
```

Run one worker/process. No live upstream is configured and no persistent server has been left running.

## Remaining live verification

- Use the research at `../medu/docs/MUSIC-INTELLIGENCE-RESEARCH.md` and AudioMuse-AI's documented API as references.
- Configure real Jellyfin URL, indexing credentials, AudioMuse URL/token/server and optional read-only mapping in `.env`.
- Complete AudioMuse's own setup wizard, configure its Jellyfin account and CLAP, then perform the initial neural scan.
- Exercise native client login, WebSockets, streaming/seek, playback reporting, Smart Instant Mix and media library restrictions.
- Verify cross-container DNS, published Jellyfin URL, proxy/TLS and IP-based local/remote policy behavior on the target host.
- Evaluate actual quality, library size performance and GPU VRAM on the target hardware; tune one worker for 4–6 GB VRAM.
- Full neural stack and NVIDIA Compose overlays were validated syntactically only, not launched on the target server.

## Blockers / required deployment values

- Jellyfin URL and indexing credentials have not been supplied; use placeholders in `.env.example`.
- No live Jellyfin/client compatibility or GPU benchmark can be claimed until deployment is configured.
