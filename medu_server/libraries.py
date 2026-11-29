"""Which Jellyfin music library each song, radio and playlist belongs to.

Everything a listener makes (a radio, a playlist) belongs to the library selected when it
was made, and shows only there; "All Libraries" (no library_id) shows everything. Nothing
is deleted when the listener switches: it just isn't shown until they switch back.
Radios and playlists made before libraries were tracked are assigned once, from their
songs (or the artist's songs); a search radio from then goes to the largest library."""
import asyncio
import json
import logging
from collections import Counter
from urllib.parse import quote

from fastapi import HTTPException

logger = logging.getLogger(__name__)


def ensure_tables(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS track_library (
            item_id TEXT, library_id TEXT, PRIMARY KEY(item_id, library_id)
        );
        CREATE INDEX IF NOT EXISTS track_library_library ON track_library(library_id);
        -- source: 'created' (a client said where it was made) or 'inferred' (from its songs)
        CREATE TABLE IF NOT EXISTS playlist_library (
            user_id TEXT, playlist_id TEXT, library_id TEXT NOT NULL, source TEXT NOT NULL,
            PRIMARY KEY(user_id, playlist_id)
        );
    """)


def normal(library_id):
    """Library ids compare without dashes or case, as Jellyfin GUIDs vary."""
    return str(library_id).replace("-", "").lower() if library_id else ""


async def record(catalogue, token, user_id):
    """After a sync: remember the music libraries, their folders and their songs. Never fails
    the sync; when Jellyfin refuses a step, what was known before is kept."""
    client, base, headers = catalogue.client, catalogue.settings.jellyfin_url, catalogue.auth(token)
    try:
        response = await client.get(base + "/Library/VirtualFolders", headers=headers, timeout=30)
        response.raise_for_status()
        folders = [f for f in response.json()
                   if str(f.get("CollectionType") or "").lower() == "music"]
        roots = sorted({str(location) for folder in folders
                        for location in folder.get("Locations") or []
                        if isinstance(location, str) and location.startswith("/")})
        catalogue.set_meta("music_library_roots", json.dumps(roots))
    except Exception:  # listing folders needs an admin account
        logger.warning("Could not list Jellyfin's music folders; keeping the known folders")
    try:
        response = await client.get(base + f"/Users/{quote(user_id, safe='')}/Views",
                                    headers=headers, timeout=30)
        response.raise_for_status()
        views = [{"id": normal(v["Id"]), "name": str(v.get("Name") or "")[:200]}
                 for v in response.json().get("Items", [])
                 if str(v.get("CollectionType") or "").lower() == "music" and v.get("Id")]
        members = []
        for view in views:
            start = 0
            while True:
                response = await client.get(
                    base + f"/Users/{quote(user_id, safe='')}/Items", headers=headers, timeout=60,
                    params={"Recursive": "true", "IncludeItemTypes": "Audio",
                            "ParentId": view["id"], "StartIndex": start, "Limit": 1000,
                            "EnableImages": "false", "EnableUserData": "false"})
                response.raise_for_status()
                items = response.json().get("Items", [])
                members += [(normal(item["Id"]), view["id"]) for item in items if item.get("Id")]
                start += len(items)
                if len(items) < 1000:
                    break
                await asyncio.sleep(0)
            view["tracks"] = start
    except Exception:
        logger.warning("Could not list each music library's songs; keeping the known ones")
        return
    with catalogue.db() as db:
        ensure_tables(db)
        db.execute("DELETE FROM track_library")
        db.executemany("INSERT OR IGNORE INTO track_library VALUES (?, ?)", members)
    catalogue.set_meta("music_libraries", json.dumps(views))


def known(catalogue):
    """[{id, name, tracks}] of the music libraries, as of the last sync."""
    try:
        value = json.loads(catalogue.meta("music_libraries", "[]"))
    except ValueError:
        return []
    return [v for v in value if isinstance(v, dict) and v.get("id")] if isinstance(value, list) \
        else []


def largest(catalogue):
    libraries = known(catalogue)
    return max(libraries, key=lambda v: v.get("tracks") or 0)["id"] if libraries else None


def library_of(db, item_ids):
    """The library most of these songs are in (None if none are known)."""
    counts = Counter()
    for start in range(0, len(item_ids), 500):
        batch = item_ids[start:start + 500]
        counts.update(r[0] for r in db.execute(
            f"SELECT library_id FROM track_library WHERE item_id IN "
            f"({','.join('?' * len(batch))})", batch))
    return counts.most_common(1)[0][0] if counts else None


def tracks(catalogue, item_ids):
    """{item_id: library_id} for these songs (the first library, if a song is in two)."""
    wanted = {normal(i): i for i in item_ids}
    found = {}
    with catalogue.db() as db:
        ensure_tables(db)
        for start in range(0, len(item_ids), 500):
            batch = list(wanted)[start:start + 500]
            for row in db.execute(f"SELECT item_id, library_id FROM track_library WHERE "
                                  f"item_id IN ({','.join('?' * len(batch))}) ORDER BY "
                                  "library_id", batch):
                found.setdefault(wanted[row[0]], row[1])
    return found


def members(catalogue, library_id, item_ids):
    """The normalised ids among these songs that are in this library, or None when the
    library's songs aren't known yet (before its first sync)."""
    library = normal(library_id)
    with catalogue.db() as db:
        ensure_tables(db)
        if not db.execute("SELECT 1 FROM track_library WHERE library_id=? LIMIT 1",
                          (library,)).fetchone():
            return None
        wanted = list({normal(i) for i in item_ids})
        found = set()
        for start in range(0, len(wanted), 500):
            batch = wanted[start:start + 500]
            found.update(r[0] for r in db.execute(
                f"SELECT item_id FROM track_library WHERE library_id=? AND item_id IN "
                f"({','.join('?' * len(batch))})", [library, *batch]))
        return found


async def resolve_radios(catalogue, jellyfin, identity):
    """Give radios saved before libraries were tracked (library NULL) their library."""
    with catalogue.db() as db:
        rows = db.execute("SELECT key, data FROM radio_stations WHERE user_id=? AND library "
                          "IS NULL", (identity.user_id,)).fetchall()
    fallback = largest(catalogue)
    if not rows or not fallback:
        return
    views = [v["id"] for v in known(catalogue)]
    for row in rows:
        library = fallback
        if row["key"].startswith("artist:"):
            artist = row["key"].split(":", 1)[1]
            counts = {}
            for view in views:
                try:
                    page = await jellyfin.items(identity, ArtistIds=artist, ParentId=view,
                                                Limit=0)
                    counts[view] = page.get("TotalRecordCount") or 0
                except HTTPException:
                    continue
            if counts and max(counts.values()) > 0:
                library = max(counts, key=counts.get)
        with catalogue.db() as db:
            # Another device may have saved the same radio in that library since.
            clash = db.execute("SELECT 1 FROM radio_stations WHERE user_id=? AND library=? AND "
                               "key=?", (identity.user_id, library, row["key"])).fetchone()
            if clash:
                db.execute("DELETE FROM radio_stations WHERE user_id=? AND library IS NULL AND "
                           "key=?", (identity.user_id, row["key"]))
            else:
                db.execute("UPDATE radio_stations SET library=? WHERE user_id=? AND library IS "
                           "NULL AND key=?", (library, identity.user_id, row["key"]))


def claim_playlist(catalogue, user_id, playlist_id, library_id):
    """A client says where a playlist was made. A playlist made in a library stays there; a
    claim replaces only a guess from its songs."""
    with catalogue.db() as db:
        ensure_tables(db)
        db.execute(
            "INSERT INTO playlist_library VALUES (?, ?, ?, 'created') "
            "ON CONFLICT(user_id, playlist_id) DO UPDATE SET library_id=excluded.library_id, "
            "source='created' WHERE source != 'created'",
            (user_id, normal(playlist_id), normal(library_id)))


def playlist_owners(catalogue, user_id):
    with catalogue.db() as db:
        ensure_tables(db)
        return {r[0]: r[1] for r in db.execute(
            "SELECT playlist_id, library_id FROM playlist_library WHERE user_id=?", (user_id,))}


async def playlist_libraries(catalogue, jellyfin, identity):
    """{playlist_id: library_id} for every playlist of the user ("" = made in All Libraries).
    Playlists not seen before get a library from their songs."""
    owners = playlist_owners(catalogue, identity.user_id)
    page = await jellyfin.items(identity, IncludeItemTypes="Playlist", EnableImages="false",
                                EnableUserData="false")
    playlists = [p["Id"] for p in page.get("Items", []) if p.get("Id")]
    fallback = largest(catalogue)
    unknown = [p for p in playlists if normal(p) not in owners]
    if unknown and fallback:
        limit = asyncio.Semaphore(8)

        async def guess(playlist_id):
            async with limit:
                try:
                    items = await jellyfin.request(
                        "GET", f"/Playlists/{quote(playlist_id, safe='')}/Items", identity,
                        params={"UserId": identity.user_id, "EnableImages": "false",
                                "EnableUserData": "false"})
                except HTTPException:
                    return playlist_id, None
            ids = [normal(i["Id"]) for i in items.get("Items", []) if i.get("Id")]
            with catalogue.db() as db:
                return playlist_id, library_of(db, ids) if ids else fallback

        guesses = await asyncio.gather(*(guess(p) for p in unknown))
        with catalogue.db() as db:
            db.executemany(
                "INSERT OR IGNORE INTO playlist_library VALUES (?, ?, ?, 'inferred')",
                [(identity.user_id, normal(p), lib) for p, lib in guesses if lib])
        owners = playlist_owners(catalogue, identity.user_id)
    return {p: owners[normal(p)] for p in playlists if normal(p) in owners}
