import json
import time
import uuid

from fastapi import HTTPException

from . import libraries


class Experience:
    """User-owned state. Never persist Jellyfin credentials or client request bodies."""

    def __init__(self, catalogue):
        self.catalogue = catalogue
        with self.catalogue.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS feedback (
                    user_id TEXT, item_id TEXT, rating TEXT NOT NULL, updated REAL NOT NULL,
                    PRIMARY KEY(user_id, item_id)
                );
                CREATE TABLE IF NOT EXISTS events (
                    user_id TEXT, event_id TEXT, item_id TEXT, kind TEXT,
                    listened REAL, created REAL, PRIMARY KEY(user_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS listening (
                    user_id TEXT, session_id TEXT, item_id TEXT, position REAL,
                    listened REAL, updated REAL, PRIMARY KEY(user_id, session_id)
                );
                CREATE TABLE IF NOT EXISTS radio (
                    id TEXT PRIMARY KEY, user_id TEXT, seed TEXT, library TEXT,
                    visited TEXT NOT NULL, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS exposures (
                    user_id TEXT, item_id TEXT, created REAL, request_id TEXT
                );
                CREATE TABLE IF NOT EXISTS playlist_activity (
                    user_id TEXT, playlist_id TEXT, last_played INTEGER NOT NULL,
                    last_updated INTEGER NOT NULL, etag TEXT NOT NULL,
                    PRIMARY KEY(user_id, playlist_id)
                );
                -- library: the library it was made in ('' = All Libraries; NULL = saved
                -- before libraries were tracked, assigned later by libraries.resolve_radios).
                CREATE TABLE IF NOT EXISTS radio_stations (
                    user_id TEXT, key TEXT, data TEXT NOT NULL,
                    last_played INTEGER NOT NULL, removed INTEGER NOT NULL, library TEXT
                );
                CREATE INDEX IF NOT EXISTS events_user_time ON events(user_id, created);
                CREATE INDEX IF NOT EXISTS exposures_user_time ON exposures(user_id, created);
            """)
            columns = {r[1] for r in db.execute("PRAGMA table_info(radio_stations)")}
            if "library" not in columns:
                # The same radio can now exist once per library: drop the (user, key) key.
                db.executescript("""
                    ALTER TABLE radio_stations RENAME TO radio_stations_old;
                    CREATE TABLE radio_stations (
                        user_id TEXT, key TEXT, data TEXT NOT NULL,
                        last_played INTEGER NOT NULL, removed INTEGER NOT NULL, library TEXT
                    );
                    INSERT INTO radio_stations SELECT user_id, key, data, last_played, removed,
                        NULL FROM radio_stations_old;
                    DROP TABLE radio_stations_old;
                """)
            db.execute("CREATE INDEX IF NOT EXISTS radio_stations_user "
                       "ON radio_stations(user_id, key)")
            libraries.ensure_tables(db)
        self.prune()

    def prune(self):
        with self.catalogue.db() as db:
            db.execute("DELETE FROM listening WHERE updated < ?", (time.time() - 86400,))
            db.execute("DELETE FROM radio WHERE updated < ?", (time.time() - 30 * 86400,))
            db.execute("DELETE FROM exposures WHERE created < ?", (time.time() - 90 * 86400,))
            db.execute("DELETE FROM events WHERE created < ?", (time.time() - 365 * 86400,))

    def feedback(self, user_id, item_id, rating):
        with self.catalogue.db() as db:
            db.execute(
                "INSERT INTO feedback VALUES (?, ?, ?, ?) ON CONFLICT(user_id,item_id) "
                "DO UPDATE SET rating=excluded.rating, updated=excluded.updated",
                (user_id, item_id, rating, time.time()),
            )

    def signals(self, user_id):
        with self.catalogue.db() as db:
            rows = db.execute("SELECT item_id, rating FROM feedback WHERE user_id=?", (user_id,))
            feedback = {row["item_id"]: row["rating"] for row in rows}
            recent = [row[0] for row in db.execute(
                "SELECT item_id FROM events WHERE user_id=? AND "
                "((kind='listen' AND listened>=30) OR kind='queue_add') "
                "ORDER BY created DESC LIMIT 100", (user_id,),
            )]
            exposed = {row[0] for row in db.execute(
                "SELECT item_id FROM exposures WHERE user_id=? AND created>?",
                (user_id, time.time() - 6 * 3600),
            )}
            exposed.update(row[0] for row in db.execute(
                "SELECT item_id FROM events WHERE user_id=? AND kind='skip' AND created>?",
                (user_id, time.time() - 2 * 3600),
            ))
        return feedback, recent, exposed

    def event(self, user_id, event_id, item_id, kind, listened=0):
        with self.catalogue.db() as db:
            db.execute(
                "INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, event_id, item_id, kind, listened, time.time()),
            )

    def capture(self, user_id, session_id, item_id, kind, position, paused=False):
        timestamp = time.time()
        with self.catalogue.db() as db:
            previous = db.execute(
                "SELECT * FROM listening WHERE user_id=? AND session_id=?", (user_id, session_id)
            ).fetchone()
            listened = 0
            if previous and previous["item_id"] == item_id and kind != "start":
                listened = previous["listened"]
                delta = position - previous["position"]
                elapsed = timestamp - previous["updated"]
                # Do not count seeks, large report gaps or paused playback as listening.
                if not paused and 0 <= delta <= 45 and elapsed <= 60:
                    listened += min(delta, max(0, elapsed) + 2)
            if kind == "stop":
                if not previous:
                    return
                db.execute("DELETE FROM listening WHERE user_id=? AND session_id=?",
                           (user_id, session_id))
                db.execute(
                    "INSERT OR IGNORE INTO events VALUES (?, ?, ?, 'listen', ?, ?)",
                    (user_id, str(uuid.uuid4()), item_id, listened, timestamp),
                )
            else:
                db.execute(
                    "INSERT INTO listening VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id,session_id) DO UPDATE SET item_id=excluded.item_id, "
                    "position=excluded.position, listened=excluded.listened, "
                    "updated=excluded.updated",
                    (user_id, session_id, item_id, position, listened, timestamp),
                )

    def expose(self, user_id, ids, request_id):
        with self.catalogue.db() as db:
            db.executemany("INSERT INTO exposures VALUES (?, ?, ?, ?)", [
                (user_id, item_id, time.time(), request_id) for item_id in ids
            ])

    def create_radio(self, user_id, seed, library):
        session_id = str(uuid.uuid4())
        with self.catalogue.db() as db:
            db.execute("INSERT INTO radio VALUES (?, ?, ?, ?, '[]', ?)",
                       (session_id, user_id, seed, library, time.time()))
        return session_id

    def radio(self, user_id, session_id):
        with self.catalogue.db() as db:
            row = db.execute("SELECT * FROM radio WHERE id=? AND user_id=?",
                             (session_id, user_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Radio session not found")
        return {**dict(row), "visited": json.loads(row["visited"])}

    def advance(self, user_id, session_id, visited):
        with self.catalogue.db() as db:
            db.execute("UPDATE radio SET visited=?, updated=? WHERE id=? AND user_id=?",
                       (json.dumps(visited[-5000:]), time.time(), session_id, user_id))

    # Playlists a user played or changed, for the clients' Home shelves. Times are
    # milliseconds since the epoch as the devices saw them; the newest value wins.
    PLAYLIST_ACTIVITY_LIMIT = 500

    def playlist_activity(self, user_id):
        """Each entry carries the playlist's library_id when known (see libraries)."""
        owners = libraries.playlist_owners(self.catalogue, user_id)
        with self.catalogue.db() as db:
            rows = db.execute(
                "SELECT playlist_id, last_played, last_updated, etag FROM playlist_activity "
                "WHERE user_id=?", (user_id,))
            return {row["playlist_id"]: {
                "last_played": row["last_played"], "last_updated": row["last_updated"],
                "etag": row["etag"],
                "library_id": owners.get(libraries.normal(row["playlist_id"]))} for row in rows}

    def record_playlist_activity(self, user_id, entries):
        """Merge `{playlist_id: {last_played, last_updated, etag}}`. Times only move forward;
        the etag goes with the newest `last_updated` (or fills an empty one). An entry's
        library_id says where the playlist was made."""
        for playlist_id, entry in entries.items():
            if entry.get("library_id") is not None:
                libraries.claim_playlist(self.catalogue, user_id, playlist_id,
                                         entry["library_id"])
        with self.catalogue.db() as db:
            db.executemany(
                "INSERT INTO playlist_activity VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, playlist_id) DO UPDATE SET "
                "etag=CASE WHEN excluded.etag != '' AND (excluded.last_updated > last_updated "
                "OR etag = '') THEN excluded.etag ELSE etag END, "
                "last_played=max(last_played, excluded.last_played), "
                "last_updated=max(last_updated, excluded.last_updated)",
                [(user_id, playlist_id, entry["last_played"], entry["last_updated"],
                  entry["etag"]) for playlist_id, entry in entries.items()],
            )
            # Keep the newest entries; the shelves show far fewer.
            db.execute(
                "DELETE FROM playlist_activity WHERE user_id=? AND playlist_id NOT IN ("
                "SELECT playlist_id FROM playlist_activity WHERE user_id=? "
                "ORDER BY max(last_played, last_updated) DESC LIMIT ?)",
                (user_id, user_id, self.PLAYLIST_ACTIVITY_LIMIT),
            )

    # Radios a user played (from a search, a taste pill or an artist), for the clients'
    # My radios and Recent radios. A removal is kept as a time so it reaches every device;
    # playing the radio again later brings it back.
    RADIO_STATIONS_LIMIT = 300  # per user, over all libraries

    def radio_stations(self, user_id, library_id=None):
        """Radios made in `library_id`, or every radio when it is None (All Libraries)."""
        where, args = "user_id=?", [user_id]
        if library_id is not None:
            where, args = where + " AND library=?", args + [libraries.normal(library_id)]
        with self.catalogue.db() as db:
            rows = db.execute(
                f"SELECT data, last_played, removed, library FROM radio_stations WHERE {where} "
                "ORDER BY last_played DESC", args)
            return [{**json.loads(row["data"]), "library_id": row["library"],
                     "last_played": row["last_played"], "removed": row["removed"]}
                    for row in rows]

    def record_radio_stations(self, user_id, stations):
        """Merge `[{key, library_id, …, last_played, removed}]` per library: times only move
        forward, a radio made from a search stays yours, and the details come from the
        newest play. Without a library_id (an older app) the radio's existing entry is used."""
        with self.catalogue.db() as db:
            for station in stations:
                key, library = station["key"], station.get("library_id")
                if library is None:
                    row = db.execute(
                        "SELECT rowid, data, last_played, removed, library FROM radio_stations "
                        "WHERE user_id=? AND key=? ORDER BY last_played DESC LIMIT 1",
                        (user_id, key)).fetchone()
                    library = row["library"] if row else None
                else:
                    library = libraries.normal(library)
                    row = db.execute(
                        "SELECT rowid, data, last_played, removed, library FROM radio_stations "
                        "WHERE user_id=? AND key=? AND library=?",
                        (user_id, key, library)).fetchone()
                details = {k: v for k, v in station.items()
                           if k not in ("last_played", "removed", "library_id")}
                last_played, removed = station["last_played"], station["removed"]
                if row:
                    old = json.loads(row["data"])
                    if row["last_played"] > last_played:
                        details, old = old, details
                    details["mine"] = bool(details.get("mine") or old.get("mine"))
                    details["image_id"] = details.get("image_id") or old.get("image_id", "")
                    last_played = max(last_played, row["last_played"])
                    removed = max(removed, row["removed"])
                    db.execute("UPDATE radio_stations SET data=?, last_played=?, removed=? "
                               "WHERE rowid=?", (json.dumps(details), last_played, removed,
                                                 row["rowid"]))
                else:
                    db.execute("INSERT INTO radio_stations VALUES (?, ?, ?, ?, ?, ?)",
                               (user_id, key, json.dumps(details), last_played, removed,
                                library))
            db.execute(
                "DELETE FROM radio_stations WHERE user_id=? AND rowid NOT IN ("
                "SELECT rowid FROM radio_stations WHERE user_id=? "
                "ORDER BY max(last_played, removed) DESC LIMIT ?)",
                (user_id, user_id, self.RADIO_STATIONS_LIMIT))

    def forget(self, user_id):
        with self.catalogue.db() as db:
            for table in ("feedback", "events", "listening", "radio", "exposures",
                          "playlist_activity", "radio_stations", "playlist_library"):
                db.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))

    def clear_recording(self, user_id, session_id):
        with self.catalogue.db() as db:
            db.execute(
                "DELETE FROM listening WHERE user_id=? AND session_id=?", (user_id, session_id)
            )
