"""SQLite state: remote files, auto-sync rules (pins + patterns), download history."""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    profile     TEXT    NOT NULL,
    remote_path TEXT    NOT NULL UNIQUE,
    rel_path    TEXT    NOT NULL,
    size        INTEGER NOT NULL DEFAULT 0,
    mtime       INTEGER NOT NULL DEFAULT 0,
    status      TEXT    NOT NULL DEFAULT 'remote',  -- remote|queued|downloading|local|failed
    local_path  TEXT,
    bytes_done  INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    seen        INTEGER NOT NULL DEFAULT 1,
    updated     REAL    NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_files_profile ON files(profile);
CREATE INDEX IF NOT EXISTS idx_files_status  ON files(status);

CREATE TABLE IF NOT EXISTS pins (
    profile TEXT NOT NULL,
    item    TEXT NOT NULL,
    PRIMARY KEY (profile, item)
);

CREATE TABLE IF NOT EXISTS patterns (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    pattern TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    media_key     TEXT    NOT NULL,
    profile       TEXT,
    name          TEXT,
    resolution    TEXT,
    source        TEXT,
    quality_rank  INTEGER NOT NULL DEFAULT 0,
    size          INTEGER NOT NULL DEFAULT 0,
    local_path    TEXT,
    downloaded_at REAL    NOT NULL DEFAULT 0,
    UNIQUE (media_key, size)
);
CREATE INDEX IF NOT EXISTS idx_history_key ON history(media_key);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- throughput, one row per minute (graph history; kept 7 days)
CREATE TABLE IF NOT EXISTS rate_log (
    ts      INTEGER PRIMARY KEY,   -- minute start (epoch seconds)
    avg_bps REAL NOT NULL,
    peak_bps REAL NOT NULL
);

-- one row per finished download attempt
CREATE TABLE IF NOT EXISTS transfer_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,         -- finished
    profile TEXT,
    name    TEXT,
    size    INTEGER NOT NULL DEFAULT 0,
    seconds REAL NOT NULL DEFAULT 0,
    ok      INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_transfer_ts ON transfer_log(ts);

-- cover + ratings per item (imdb_id NULL = looked up, no match)
CREATE TABLE IF NOT EXISTS metadata (
    profile     TEXT NOT NULL,
    name        TEXT NOT NULL,
    imdb_id     TEXT,
    title       TEXT,
    year        TEXT,
    imdb_rating TEXT,
    rt_rating   TEXT,
    poster      TEXT,
    fetched_at  REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (profile, name)
);
"""


class State:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        try:  # migration: has the file behind a history row been deleted?
            self._conn.execute("ALTER TABLE history ADD COLUMN missing INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass  # column already exists
        try:  # migration: short synopsis per title
            self._conn.execute("ALTER TABLE metadata ADD COLUMN plot TEXT")
        except sqlite3.OperationalError:
            pass
        self._conn.commit()

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return cur

    # --- meta (small persisted values, e.g. last scan time) ----------------
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self._exec("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self._exec("INSERT INTO meta (key, value) VALUES (?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # --- scanning ---------------------------------------------------------
    def restore_active(self) -> List[int]:
        """After a restart: a running download goes back to 'queued' (it continues
        from lftp's status file); paused stays paused. Returns ids to re-queue,
        oldest first."""
        with self._lock:
            self._conn.execute("UPDATE files SET status='queued' WHERE status='downloading'")
            self._conn.commit()
            return [r["id"] for r in self._conn.execute(
                "SELECT id FROM files WHERE status='queued' ORDER BY updated").fetchall()]

    def reset_active(self) -> None:
        """Clear stale queued/downloading rows left by a prior run (the in-memory
        queue does not survive a restart)."""
        self._exec("UPDATE files SET status='remote', bytes_done=0 "
                   "WHERE status IN ('queued','downloading','paused')")

    def begin_scan(self, profile: str) -> None:
        self._exec("UPDATE files SET seen=0 WHERE profile=?", (profile,))

    def upsert_file(self, profile, remote_path, rel_path, size, mtime) -> None:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM files WHERE remote_path=?", (remote_path,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO files(profile,remote_path,rel_path,size,mtime,status,seen,updated)"
                    " VALUES(?,?,?,?,?,'remote',1,?)",
                    (profile, remote_path, rel_path, size, mtime, now),
                )
            else:
                self._conn.execute(
                    "UPDATE files SET size=?, mtime=?, seen=1, updated=? WHERE id=?",
                    (size, mtime, now, row["id"]),
                )
            self._conn.commit()

    def sync_files(self, profile: str, files: list) -> None:
        """Replace a profile's remote listing in ONE transaction:
        files = [(remote_path, rel_path, size, mtime)]. Same effect as
        begin_scan + upsert_file per row + end_scan, without a commit per file."""
        now = time.time()
        with self._lock:
            c = self._conn
            c.execute("UPDATE files SET seen=0 WHERE profile=?", (profile,))
            c.executemany(
                "INSERT INTO files(profile,remote_path,rel_path,size,mtime,status,seen,updated)"
                " VALUES(?,?,?,?,?,'remote',1,?)"
                " ON CONFLICT(remote_path) DO UPDATE SET"
                " size=excluded.size, mtime=excluded.mtime, seen=1, updated=excluded.updated",
                [(profile, rp, rel, size, mtime, now) for rp, rel, size, mtime in files])
            c.execute("DELETE FROM files WHERE profile=? AND seen=0 AND status IN ('remote','failed')",
                      (profile,))
            c.commit()

    def end_scan(self, profile: str) -> None:
        self._exec(
            "DELETE FROM files WHERE profile=? AND seen=0 AND status IN ('remote','failed')",
            (profile,),
        )

    # --- file status ------------------------------------------------------
    def set_status(self, file_id: int, status: str, *, local_path=None,
                   bytes_done=None, error=None) -> None:
        sets = ["status=?", "updated=?"]
        args: List[Any] = [status, time.time()]
        if local_path is not None:
            sets.append("local_path=?"); args.append(local_path)
        if bytes_done is not None:
            sets.append("bytes_done=?"); args.append(bytes_done)
        sets.append("error=?"); args.append(error)
        args.append(file_id)
        self._exec(f"UPDATE files SET {', '.join(sets)} WHERE id=?", tuple(args))

    def delete_file(self, file_id: int) -> None:
        self._exec("DELETE FROM files WHERE id=?", (file_id,))

    def update_bytes(self, file_id: int, n: int) -> None:
        self._exec("UPDATE files SET bytes_done=? WHERE id=?", (n, file_id))

    def get_file(self, file_id: int) -> Optional[Dict[str, Any]]:
        row = self._conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return dict(row) if row else None

    def list_files(self, profile: Optional[str] = None,
                   status: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM files WHERE 1=1"
        args: List[Any] = []
        if profile:
            sql += " AND profile=?"; args.append(profile)
        if status:
            sql += " AND status=?"; args.append(status)
        sql += " ORDER BY rel_path"
        return [dict(r) for r in self._conn.execute(sql, tuple(args)).fetchall()]

    # --- pins -------------------------------------------------------------
    def toggle_pin(self, profile: str, item: str) -> bool:
        if self.is_pinned(profile, item):
            self._exec("DELETE FROM pins WHERE profile=? AND item=?", (profile, item))
            return False
        self._exec("INSERT OR IGNORE INTO pins(profile,item) VALUES(?,?)", (profile, item))
        return True

    def is_pinned(self, profile: str, item: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM pins WHERE profile=? AND item=?", (profile, item)
        ).fetchone() is not None

    def list_pins(self, profile: str) -> List[str]:
        return [r["item"] for r in self._conn.execute(
            "SELECT item FROM pins WHERE profile=?", (profile,)).fetchall()]

    # --- patterns ---------------------------------------------------------
    def add_pattern(self, profile: str, pattern: str) -> None:
        pattern = pattern.strip()
        if pattern:
            self._exec("INSERT INTO patterns(profile,pattern) VALUES(?,?)", (profile, pattern))

    def add_patterns(self, profile: str, patterns: List[str]) -> tuple:
        """Bulk add; skips ones already there (case-insensitive). -> (added, skipped)"""
        have = {p["pattern"].lower() for p in self.list_patterns(profile)}
        added = 0
        for pat in patterns:
            if pat.lower() in have:
                continue
            self.add_pattern(profile, pat)
            have.add(pat.lower())
            added += 1
        return added, len(patterns) - added

    def del_pattern(self, pattern_id: int) -> None:
        self._exec("DELETE FROM patterns WHERE id=?", (pattern_id,))

    def list_patterns(self, profile: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(
            "SELECT id, pattern FROM patterns WHERE profile=? ORDER BY pattern",
            (profile,)).fetchall()]

    # --- history ----------------------------------------------------------
    def add_history(self, media_key, profile, name, resolution, source,
                    quality_rank, size, local_path) -> None:
        self._exec(
            "INSERT OR IGNORE INTO history"
            "(media_key,profile,name,resolution,source,quality_rank,size,local_path,downloaded_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (media_key, profile, name, resolution, source, quality_rank, size,
             local_path, time.time()),
        )

    def rekey_history(self, key_for) -> int:
        """Recompute every history row's media_key with key_for(profile, name) (None = keep).
        A row whose new key+size already exists is a duplicate and is dropped."""
        changed = 0
        with self._lock:
            rows = self._conn.execute("SELECT id, profile, name, media_key FROM history").fetchall()
            for r in rows:
                new = key_for(r["profile"], r["name"] or "")
                if not new or new == r["media_key"]:
                    continue
                try:
                    self._conn.execute("UPDATE history SET media_key=? WHERE id=?", (new, r["id"]))
                except sqlite3.IntegrityError:
                    self._conn.execute("DELETE FROM history WHERE id=?", (r["id"],))
                changed += 1
            self._conn.commit()
        return changed

    def history_for(self, media_key: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT COUNT(*) n, MAX(quality_rank) max_rank, MIN(size) min_size "
            "FROM history WHERE media_key=?", (media_key,)
        ).fetchone()
        if not row or row["n"] == 0:
            return None
        return {"count": row["n"], "max_rank": row["max_rank"], "min_size": row["min_size"]}

    def history_detail(self, media_key: str) -> Optional[Dict[str, Any]]:
        """The largest owned copy for a key (the one worth replacing to save space)."""
        row = self._conn.execute(
            "SELECT name, size, local_path FROM history WHERE media_key=? AND missing=0"
            " ORDER BY size DESC LIMIT 1",
            (media_key,),
        ).fetchone()
        return dict(row) if row else None

    def history_keys(self) -> set:
        """Keys with a copy still on disk (owned)."""
        return {r["media_key"] for r in self._conn.execute(
            "SELECT DISTINCT media_key FROM history WHERE missing=0").fetchall()}

    def history_gone_keys(self) -> set:
        """Keys downloaded before whose every copy has since been deleted."""
        return {r["media_key"] for r in self._conn.execute(
            "SELECT media_key FROM history GROUP BY media_key HAVING MIN(missing)=1").fetchall()}

    def refresh_history_presence(self, roots: List[str]) -> str:
        """Flag history rows whose file has been deleted. Skipped when a library root
        is unreachable or most files look gone (an unmounted disk, not deletions)."""
        # A profile folder may not exist yet (nothing downloaded there); the mount
        # holding the folders must exist and be non-empty.
        for mount in {os.path.dirname(r.rstrip("/")) or "/" for r in roots}:
            try:
                if not os.listdir(mount):
                    return f"skipped: {mount} is empty (not mounted?)"
            except OSError:
                return f"skipped: {mount} unreachable"
        rows = self._conn.execute("SELECT id, local_path FROM history").fetchall()
        missing = [r["id"] for r in rows if not (r["local_path"] and os.path.exists(r["local_path"]))]
        if rows and len(missing) > len(rows) // 2:
            return f"skipped: {len(missing)}/{len(rows)} look deleted (disk problem?)"
        with self._lock:
            self._conn.execute("UPDATE history SET missing=0")
            self._conn.executemany("UPDATE history SET missing=1 WHERE id=?", [(i,) for i in missing])
            self._conn.commit()
        return f"{len(missing)}/{len(rows)} deleted"

    # --- stats (rate history, finished transfers) ----------------------------
    def add_rate(self, ts: int, avg_bps: float, peak_bps: float) -> None:
        self._exec("INSERT OR REPLACE INTO rate_log(ts,avg_bps,peak_bps) VALUES(?,?,?)",
                   (ts, avg_bps, peak_bps))
        if ts % 3600 == 0:  # hourly: keep a week
            self._exec("DELETE FROM rate_log WHERE ts < ?", (ts - 7 * 86400,))

    def rate_since(self, since: float) -> List[tuple]:
        return [tuple(r) for r in self._conn.execute(
            "SELECT ts, avg_bps, peak_bps FROM rate_log WHERE ts >= ? ORDER BY ts", (since,)).fetchall()]

    def log_transfer(self, profile, name, size, seconds, ok) -> None:
        self._exec("INSERT INTO transfer_log(ts,profile,name,size,seconds,ok) VALUES(?,?,?,?,?,?)",
                   (time.time(), profile, name, size, seconds, 1 if ok else 0))

    def transfers_since(self, since: float) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(
            "SELECT * FROM transfer_log WHERE ts >= ? ORDER BY ts DESC", (since,)).fetchall()]

    def status_counts(self) -> Dict[str, Any]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) n, COALESCE(SUM(size),0) b FROM files"
            " WHERE status IN ('queued','downloading','paused') GROUP BY status").fetchall()
        return {r["status"]: {"n": r["n"], "bytes": r["b"]} for r in rows}

    # --- metadata (covers + ratings) ----------------------------------------
    def metadata_map(self, profile: str) -> Dict[str, Dict[str, Any]]:
        return {r["name"]: dict(r) for r in self._conn.execute(
            "SELECT * FROM metadata WHERE profile=?", (profile,)).fetchall()}

    def set_metadata(self, profile, name, imdb_id, title, year, imdb_rating,
                     rt_rating, poster, plot=None) -> None:
        self._exec(
            "INSERT OR REPLACE INTO metadata"
            "(profile,name,imdb_id,title,year,imdb_rating,rt_rating,poster,plot,fetched_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (profile, name, imdb_id, title, year, imdb_rating, rt_rating, poster, plot, time.time()))

    def prune_metadata(self, profile: str, keep: set) -> None:
        gone = [n for n in self.metadata_map(profile) if n not in keep]
        with self._lock:
            self._conn.executemany("DELETE FROM metadata WHERE profile=? AND name=?",
                                   [(profile, n) for n in gone])
            self._conn.commit()

    def metadata_posters(self) -> set:
        return {r["poster"] for r in self._conn.execute(
            "SELECT DISTINCT poster FROM metadata WHERE poster IS NOT NULL").fetchall()}

    def list_history(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(
            "SELECT * FROM history ORDER BY downloaded_at DESC").fetchall()]

    def del_history(self, hid: int) -> None:
        self._exec("DELETE FROM history WHERE id=?", (hid,))

    def clear_history(self) -> None:
        self._exec("DELETE FROM history")
