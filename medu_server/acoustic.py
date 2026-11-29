import asyncio
import heapq
import json
import logging
import math
import shutil
import subprocess
from pathlib import Path

import numpy as np

from . import activity
from .catalogue import Progress, now

VERSION = "spectral-v1"

logger = logging.getLogger(__name__)


def map_path(path: str, mapping: dict[str, str]):
    """Longest component prefix wins; resolved paths cannot escape the mounted root."""
    source_path = Path(path)
    for source, target in sorted(mapping.items(), key=lambda row: len(row[0]), reverse=True):
        try:
            relative = source_path.relative_to(Path(source))
        except ValueError:
            continue
        root = Path(target).resolve()
        result = (root / relative).resolve()
        if result.is_relative_to(root):
            return result
    return None


def effective_map(explicit, library_roots):
    """MUSIC_PATH_MAP plus every Jellyfin music folder this machine sees at the same path.

    Explicit entries win: a library folder inside a mapped source is already covered. A
    folder that doesn't exist here (e.g. inside a container) is left out, never guessed."""
    mapping = dict(explicit)
    for root in library_roots:
        root_path = Path(root)
        if any(root_path.is_relative_to(Path(source)) for source in explicit):
            continue
        if root_path.is_absolute() and root_path.is_dir():
            mapping[root] = root
    return mapping


# Why a file failed, in words for the status page (keyed by the exception message).
REASONS = {
    "Unavailable mapped file": "File not found on disk",
    "File changed during analysis": "The file changed while it was being analysed",
    "No decodable audio": "No readable audio: the file is damaged or not audio",
    "Silent or invalid audio": "The audio is silent",
}


def failure_reason(error):
    if isinstance(error, subprocess.TimeoutExpired):
        return "Decoding took too long"
    if isinstance(error, subprocess.CalledProcessError):
        return "ffmpeg couldn't decode the file"
    if isinstance(error, OSError):
        return "Couldn't read the file"
    return REASONS.get(str(error), str(error)[:200] or "Analysis failed")


def diagnose(path, ffmpeg):
    """ffmpeg's own first error for a file (e.g. "Header missing"), for the failure list."""
    try:
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
             "-i", str(path), "-t", "120", "-vn", "-f", "null", "-"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = [line.split("] ", 1)[-1].strip() for line in result.stderr.splitlines() if line.strip()]
    seen = []
    for line in lines:
        if line not in seen:
            seen.append(line)
    return "; ".join(seen[:2])[:300]


def analyze(path, ffmpeg):
    """Deterministic acoustic baseline, not a learned neural embedding.

    Decode at most three 20-second excerpts. Fixed features mix log-frequency timbre
    and chroma. There is intentionally no claim of mood or text understanding.
    """
    vectors = []
    for offset in (0, 40, 100):
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
             "-ss", str(offset), "-i", str(path),
             "-t", "20", "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45, check=True,
        )
        samples = np.frombuffer(result.stdout, dtype="<f4")
        if len(samples) < 2048:
            continue
        frames = np.lib.stride_tricks.sliding_window_view(samples, 2048)[::1024]
        spectrum = np.abs(np.fft.rfft(frames * np.hanning(2048))) ** 2
        frequencies = np.fft.rfftfreq(2048, 1 / 16000)
        edges = np.geomspace(40, 8000, 25)
        bands = np.array([
            spectrum[:, (frequencies >= lo) & (frequencies < hi)].mean()
            for lo, hi in zip(edges[:-1], edges[1:])
        ])
        bands = np.log1p(bands / (bands.mean() + 1e-12))
        pitches = np.round(69 + 12 * np.log2(np.maximum(frequencies, 1) / 440)).astype(int) % 12
        chroma = np.array([spectrum[:, (pitches == p) & (frequencies > 80)].sum()
                           for p in range(12)])
        chroma /= np.linalg.norm(chroma) + 1e-12
        vector = np.concatenate((bands / (np.linalg.norm(bands) + 1e-12), chroma * 0.35))
        vectors.append(vector)
    if not vectors:
        raise ValueError("No decodable audio")
    vector = np.mean(vectors, axis=0)
    norm = np.linalg.norm(vector)
    if norm < 1e-9 or not np.isfinite(vector).all():
        raise ValueError("Silent or invalid audio")
    return (vector / norm).tolist()


def signature_for(path):
    stat = path.stat()
    return f"{path}:{stat.st_size}:{stat.st_mtime_ns}"


class Acoustic:
    def __init__(self, catalogue):
        self.catalogue = catalogue
        self.settings = catalogue.settings
        self.task = None
        self.stopping = False
        self.shutting_down = False
        self.progress, self.total = None, 0
        with catalogue.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS acoustic_features (
                    item_id TEXT PRIMARY KEY, signature TEXT, version TEXT, vector TEXT
                );
                CREATE TABLE IF NOT EXISTS acoustic_runs (
                    id INTEGER PRIMARY KEY, state TEXT, started TEXT, finished TEXT,
                    processed INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0,
                    failed INTEGER DEFAULT 0, error TEXT
                );
                -- Files that failed. They are held (not retried) until an admin retries them.
                CREATE TABLE IF NOT EXISTS acoustic_failures (
                    item_id TEXT PRIMARY KEY, name TEXT, path TEXT, reason TEXT NOT NULL,
                    detail TEXT, first_failed TEXT NOT NULL, last_failed TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 1, deleted TEXT
                );
            """)
            failure_columns = {r[1] for r in db.execute("PRAGMA table_info(acoustic_failures)")}
            if "deleted" not in failure_columns:  # when an admin deleted the file from disk
                db.execute("ALTER TABLE acoustic_failures ADD COLUMN deleted TEXT")
            columns = {r[1] for r in db.execute("PRAGMA table_info(acoustic_runs)")}
            if "held" not in columns:  # failed files skipped because they wait for a retry
                db.execute("ALTER TABLE acoustic_runs ADD COLUMN held INTEGER DEFAULT 0")
            # A run cut short by a restart is resumed at startup (see app lifespan);
            # unchanged files are skipped, so resuming is cheap.
            db.execute("UPDATE acoustic_runs SET state='interrupted', finished=? "
                       "WHERE state='running'", (now(),))
            last = db.execute("SELECT state FROM acoustic_runs ORDER BY id DESC LIMIT 1").fetchone()
            self.resume = bool(last and last[0] == "interrupted")

    @property
    def path_map(self):
        """Where each music library's files are on this machine (see effective_map)."""
        return effective_map(self.settings.music_path_map, self.catalogue.library_roots())

    def libraries(self):
        """Each Jellyfin music folder and whether its files can be reached here."""
        mapping = self.path_map
        return [{"folder": root, "reachable": map_path(root, mapping) is not None
                 and bool(map_path(root, mapping).is_dir())}
                for root in self.catalogue.library_roots()]

    @property
    def available(self):
        return bool(self.path_map and shutil.which(self.settings.ffmpeg_path))

    def has_features(self):
        with self.catalogue.db() as db:
            return db.execute("SELECT 1 FROM acoustic_features WHERE version=? LIMIT 1",
                              (VERSION,)).fetchone() is not None

    def status(self):
        with self.catalogue.db() as db:
            recent = [dict(r) for r in db.execute(
                "SELECT * FROM acoustic_runs ORDER BY id DESC LIMIT 10")]
            last = recent[0] if recent else None
            count = db.execute("SELECT COUNT(*) FROM acoustic_features WHERE version=?",
                               (VERSION,)).fetchone()[0]
        last = dict(last) if last else None
        if last and last["state"] == "running":
            last["total"] = self.total
            # Unchanged files are skipped almost instantly, so only files still lacking
            # features count as remaining work, timed by the rate of real analyses.
            remaining = max(0, self.total - count)
            last["eta_seconds"] = (
                self.progress.eta(self.total, remaining) if self.progress else None
            )
        return {"available": self.available, "version": VERSION, "analyzed": count,
                "last_run": last, "recent": recent, "kind": "acoustic_not_neural"}

    def held_count(self):
        """Failed files still in the library: held, so not waiting for analysis."""
        with self.catalogue.db() as db:
            return db.execute("SELECT COUNT(*) FROM acoustic_failures WHERE item_id IN "
                              "(SELECT item_id FROM tracks)").fetchone()[0]

    def failures(self):
        """Files failing now. Deleted files are hidden: their row only stays (held) until the
        next sync drops the track, so a run doesn't log the missing file as a new failure."""
        with self.catalogue.db() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM acoustic_failures WHERE deleted IS NULL ORDER BY last_failed DESC")]

    def retry(self, item_ids=None):
        """Release held failures (all, or the given ones) and start a run that tries them."""
        if self.task and not self.task.done():
            return None
        # A deleted file has nothing left to retry: it stays held until it leaves the library.
        with self.catalogue.db() as db:
            if item_ids is None:
                released = db.execute(
                    "DELETE FROM acoustic_failures WHERE deleted IS NULL").rowcount
            else:
                released = sum(db.execute(
                    "DELETE FROM acoustic_failures WHERE item_id=? AND deleted IS NULL",
                    (item_id,)).rowcount for item_id in item_ids)
        return {"released": released, "run_id": self.start() if released else None}

    def delete_failed(self, item_ids):
        """Delete failed files from disk. Only files on the failure list, and only inside the
        mapped music folders. Returns what happened to each one."""
        results = {}
        for item_id in item_ids:
            with self.catalogue.db() as db:
                row = db.execute("SELECT f.deleted, t.metadata FROM acoustic_failures f "
                                 "LEFT JOIN tracks t ON t.item_id = f.item_id "
                                 "WHERE f.item_id=?", (item_id,)).fetchone()
            if row is None:
                results[item_id] = "not a failed file"
                continue
            if row["deleted"]:
                results[item_id] = "already deleted"
                continue
            metadata = json.loads(row["metadata"]) if row["metadata"] else {}
            path = map_path(metadata.get("Path", ""), self.path_map)
            if path is None:
                results[item_id] = "outside the music folders"
                continue
            try:
                path.unlink()
                outcome = "deleted"
            except FileNotFoundError:
                outcome = "already gone"
            except OSError as error:
                results[item_id] = f"couldn't delete: {error.strerror or error}"
                continue
            logger.info("Deleted failed file %s (%s)", path, item_id)
            with self.catalogue.db() as db:
                db.execute("UPDATE acoustic_failures SET deleted=? WHERE item_id=?",
                           (now(), item_id))
            results[item_id] = outcome
        return results

    def record_failure(self, item_id, metadata, error, path):
        reason = failure_reason(error)
        decode = isinstance(error, (subprocess.SubprocessError, ValueError)) and path is not None \
            and str(error) != "Unavailable mapped file"
        detail = diagnose(path, self.settings.ffmpeg_path) if decode else ""
        stamp = now()
        with self.catalogue.db() as db:
            db.execute(
                "INSERT INTO acoustic_failures(item_id, name, path, reason, detail, first_failed, "
                "last_failed, attempts) VALUES (?,?,?,?,?,?,?,1) ON CONFLICT(item_id) DO "
                "UPDATE SET name=excluded.name, path=excluded.path, reason=excluded.reason, "
                "detail=excluded.detail, last_failed=excluded.last_failed, attempts=attempts+1",
                (item_id, str(metadata.get("Name") or "")[:300],
                 str(metadata.get("Path") or "")[:1000], reason, detail, stamp, stamp))

    def start(self):
        if self.task and not self.task.done():
            return None
        self.stopping = False
        with self.catalogue.db() as db:
            run_id = db.execute("INSERT INTO acoustic_runs(state,started) VALUES ('running',?)",
                                (now(),)).lastrowid
        self.task = asyncio.create_task(self.run(run_id))
        return run_id

    def release_found(self, mapping):
        """Release held "not found" failures whose file can now be reached, e.g. after a new
        library's folder was mapped. Those files were never broken, only out of reach."""
        with self.catalogue.db() as db:
            rows = db.execute(
                "SELECT f.item_id, t.metadata FROM acoustic_failures f JOIN tracks t "
                "ON t.item_id = f.item_id WHERE f.deleted IS NULL AND f.reason=?",
                (REASONS["Unavailable mapped file"],)).fetchall()
        found = []
        for row in rows:
            try:
                path = map_path(json.loads(row["metadata"]).get("Path", ""), mapping)
                if path is not None and path.is_file():
                    found.append(row["item_id"])
            except (OSError, ValueError, TypeError):
                continue
        with self.catalogue.db() as db:
            db.executemany("DELETE FROM acoustic_failures WHERE item_id=?",
                           [(i,) for i in found])
        if found:
            logger.info("%d files that were not found are reachable now; analysing them",
                        len(found))
        return len(found)

    async def run(self, run_id):
        try:
            mapping = self.path_map  # fixed for the run, so each file isn't re-checked
            await asyncio.to_thread(self.release_found, mapping)
            with self.catalogue.db() as db:
                tracks = db.execute("SELECT item_id, metadata FROM tracks").fetchall()
            with self.catalogue.db() as db:
                held = {r[0] for r in db.execute("SELECT item_id FROM acoustic_failures")}
            self.progress, self.total = Progress(), len(tracks)
            work = 0
            for track in tracks:
                if self.stopping:
                    raise asyncio.CancelledError
                if track["item_id"] in held:  # failed before: wait for an admin's retry
                    with self.catalogue.db() as db:
                        db.execute("UPDATE acoustic_runs SET held=held+1 WHERE id=?", (run_id,))
                    continue
                outcome = "failed"
                metadata, path = {}, None
                try:
                    metadata = json.loads(track["metadata"])
                    path = map_path(metadata.get("Path", ""), mapping)
                    if path is None or not path.is_file():
                        raise ValueError("Unavailable mapped file")
                    stat = path.stat()
                    signature = signature_for(path)
                    with self.catalogue.db() as db:
                        old = db.execute("SELECT signature,version FROM acoustic_features "
                                         "WHERE item_id=?", (track["item_id"],)).fetchone()
                    if old and old["signature"] == signature and old["version"] == VERSION:
                        outcome = "skipped"
                    else:
                        vector = await asyncio.to_thread(analyze, path, self.settings.ffmpeg_path)
                        after = path.stat()
                        if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                            raise ValueError("File changed during analysis")
                        with self.catalogue.db() as db:
                            db.execute("INSERT OR REPLACE INTO acoustic_features VALUES (?,?,?,?)",
                                       (track["item_id"], signature, VERSION, json.dumps(vector)))
                        outcome = "processed"
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    await asyncio.to_thread(self.record_failure, track["item_id"], metadata,
                                            error, path)
                with self.catalogue.db() as db:
                    db.execute(f"UPDATE acoustic_runs SET {outcome}={outcome}+1 WHERE id=?",
                               (run_id,))
                if outcome != "skipped":
                    activity.count_work(self.catalogue,
                                        "local" if outcome == "processed" else "local_failed")
                    work += 1
                    self.progress.record(work)
                await asyncio.sleep(0)
            with self.catalogue.db() as db:
                db.execute("DELETE FROM acoustic_features WHERE item_id NOT IN "
                           "(SELECT item_id FROM tracks)")
                db.execute("DELETE FROM acoustic_failures WHERE item_id NOT IN "
                           "(SELECT item_id FROM tracks)")
                db.execute("UPDATE acoustic_runs SET state='completed',finished=? WHERE id=?",
                           (now(), run_id))
        except asyncio.CancelledError:
            with self.catalogue.db() as db:
                # Service shutdown is resumable; an operator's Stop is final.
                db.execute("UPDATE acoustic_runs SET state=?,finished=? WHERE id=?",
                           ("interrupted" if self.shutting_down else "cancelled", now(), run_id))
            raise
        except Exception:
            with self.catalogue.db() as db:
                db.execute("UPDATE acoustic_runs SET state='failed',finished=?,error=? WHERE id=?",
                           (now(), "Analysis failed; verify mapped files and decoder", run_id))

    async def similar(self, seed, limit):
        # Offload matrix allocation/search so a large library doesn't block the gateway loop.
        return await asyncio.to_thread(self._similar, seed, limit)

    def _similar(self, seed, limit):
        with self.catalogue.db() as db:
            rows = db.execute("SELECT f.item_id, f.vector, f.signature, t.metadata "
                              "FROM acoustic_features f JOIN tracks t ON t.item_id=f.item_id "
                              "WHERE f.version=?", (VERSION,)).fetchall()
        by_id = {row["item_id"]: row for row in rows}
        mapping = self.path_map

        def current(row):
            # On a local mount an mtime check catches replacement without reading the
            # audio again. An absent share fails closed. Checked lazily: stat-ing every
            # file in the library on each request is far too slow on network shares.
            try:
                path = map_path(json.loads(row["metadata"]).get("Path", ""), mapping)
                return (path is not None and path.is_file()
                        and signature_for(path) == row["signature"])
            except (OSError, ValueError, TypeError):
                return False

        if seed not in by_id or not current(by_id[seed]):
            return []
        try:
            query = np.array(json.loads(by_id[seed]["vector"]))
        except (ValueError, TypeError):
            return []
        scores = []
        for item_id, row in by_id.items():
            if item_id == seed:
                continue
            try:
                score = float(np.dot(query, json.loads(row["vector"])))
            except (ValueError, TypeError):
                continue
            if math.isfinite(score):
                scores.append((score, item_id))
        result = []
        # Verify candidates best-first until enough current files are found.
        for score, item_id in heapq.nlargest(len(scores), scores):
            if current(by_id[item_id]):
                result.append(item_id)
                if len(result) >= limit:
                    break
        return result

    async def close(self):
        if self.task and not self.task.done():
            # Finish the bounded per-file operation before shutdown: no detached decoder threads.
            self.stopping = True
            self.shutting_down = True
            await asyncio.gather(self.task, return_exceptions=True)
