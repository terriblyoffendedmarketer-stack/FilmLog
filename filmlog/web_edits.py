# filmlog/web_edits.py — Makes edits made on the live website permanent.
#
# Why: on Vercel the app works on a COPY of filmlog.db in /tmp, which is thrown away whenever the server
# instance recycles or the site redeploys. Every owner edit used to vanish that way.
# How: while an owner request runs, every write statement is recorded. On commit, the batch is uploaded as
# one small JSON "edit" (Vercel Blob, private store) BEFORE the local commit; if the upload fails the
# write is rolled back and the user sees an error, so nothing is ever silently lost.
#   - Any instance (new or old) replays edits it hasn't applied yet (checked at most every few seconds).
#   - scripts/apply_web_edits.py (run by scripts/auto_sync.sh on the Mac hourly / GitHub daily) folds
#     them into the real filmlog.db and pushes it, so GitHub stays the complete record.
#   - Applied edit ids live in table web_edits_applied, so replaying is safe to repeat.
#
# Usage: db.get_connection() wraps connections automatically while recording is on (see app.py hooks).
# Requires: vercel-blob (pip) + BLOB_READ_WRITE_TOKEN or a connected store (BLOB_STORE_ID + OIDC) for the
#   real store; FILMLOG_EDITS_DIR=<folder> uses a local folder instead (tests).
#
# Gotchas:
# - Rows inserted into AUTOINCREMENT tables get a time-based id (microseconds since 1970, ~1.7e15) right
#   after the INSERT, recorded as "UPDATE ... WHERE rowid = last_insert_rowid()". Plain autoincrement ids
#   would differ between the website and the Mac copy (the Jellyfin sync adds rows too), and later edits
#   that point at "journal 1042" would hit the wrong row. Callers get the new id via cursor.lastrowid.
# - Writes made through conn.cursor() are NOT recorded; app/db code only uses conn.execute(many).
# - Visitor (non-owner) writes are never recorded: they stay temporary, as before.

import base64
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

PREFIX = "filmlog-edits/"
MARKER = "filmlog-edits-latest"   # name of the newest edit; reading it is a cheap "simple" Blob op
ID_TABLES = {"user_films", "taste_attributes", "taste_model_versions",
             "recommendation_issues", "watchlist_unresolved", "journals"}
APPLIED_DDL = ("CREATE TABLE IF NOT EXISTS web_edits_applied ("
               " edit_id TEXT PRIMARY KEY, applied_at TEXT, error TEXT)")

_state = threading.local()
_id_lock = threading.Lock()
_last_id = 0


# ---------------------------------------------------------------- storage backends

class _DirBackend:
    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)

    def put(self, name, data: bytes):
        tmp = self.path / (name + ".tmp")
        tmp.write_bytes(data)
        tmp.rename(self.path / name)
        (self.path / "LATEST").write_text(name)

    def latest(self):
        p = self.path / "LATEST"
        return p.read_text() if p.exists() else None

    def names(self):
        return sorted(p.name for p in self.path.glob("*.json"))

    def get(self, name) -> bytes:
        return (self.path / name).read_bytes()


class _BlobBackend:
    def __init__(self):
        from vercel.blob.sync import put_blob, get_blob, query_blobs  # noqa: F401
        self._put, self._get, self._query = put_blob, get_blob, query_blobs

    def put(self, name, data: bytes):
        self._put(PREFIX + name, data, access="private", content_type="application/json", allow_overwrite=False)
        try:  # the edit itself is already safe; a stale marker only delays other copies until a full check
            self._put(MARKER, name.encode(), access="private", content_type="text/plain", allow_overwrite=True)
        except Exception as e:
            print("web_edits: marker update failed:", type(e).__name__, e)

    def latest(self):
        try:
            return self._get(MARKER, access="private").body.decode()
        except Exception:
            return None

    def names(self):
        return sorted(b.pathname[len(PREFIX):] for b in self._query(prefix=PREFIX, page_size=1000))

    def get(self, name) -> bytes:
        return self._get(PREFIX + name, access="private").body


_backend = None


def backend():
    """The edit store, or None when none is configured (plain local use: nothing is recorded)."""
    global _backend
    if _backend is None:
        if os.getenv("FILMLOG_EDITS_DIR"):
            _backend = _DirBackend(os.environ["FILMLOG_EDITS_DIR"])
        elif os.getenv("BLOB_READ_WRITE_TOKEN") or os.getenv("BLOB_STORE_ID"):
            _backend = _BlobBackend()
        else:
            _backend = False
    return _backend or None


# ---------------------------------------------------------------- recording

def set_recording(on: bool):
    _state.recording = bool(on) and backend() is not None


def recording() -> bool:
    return getattr(_state, "recording", False)


def _new_id() -> int:
    global _last_id
    with _id_lock:
        _last_id = max(_last_id + 1, int(time.time() * 1_000_000))
        return _last_id


def _is_write(sql: str) -> bool:
    head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
    return head in ("INSERT", "UPDATE", "DELETE", "REPLACE") and "web_edits_applied" not in sql


def _insert_table(sql: str):
    words = sql.replace("(", " ( ").split()
    up = [w.upper() for w in words]
    if "INTO" in up:
        i = up.index("INTO") + 1
        if i < len(words):
            return words[i].strip('"`[]').lower()
    return None


def _to_json(params):
    if params is None:
        return []
    if isinstance(params, dict):
        return {k: _val(v) for k, v in params.items()}
    return [_val(v) for v in params]


def _val(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        return {"__b64__": base64.b64encode(bytes(v)).decode()}
    return v


def _from_json(params):
    if isinstance(params, dict):
        return {k: _unval(v) for k, v in params.items()}
    return [_unval(v) for v in params]


def _unval(v):
    if isinstance(v, dict) and "__b64__" in v:
        return base64.b64decode(v["__b64__"])
    return v


class _Cursor:
    """A cursor whose lastrowid reports the re-numbered id."""
    def __init__(self, cur, lastrowid):
        self._cur, self.lastrowid = cur, lastrowid

    def __getattr__(self, name):
        return getattr(self._cur, name)

    def __iter__(self):
        return iter(self._cur)


class RecordingConnection:
    def __init__(self, conn):
        self._c = conn
        self._stmts = []

    def execute(self, sql, params=()):
        cur = self._c.execute(sql, params)
        if not _is_write(sql):
            return cur
        self._stmts.append([sql, _to_json(params)])
        table = _insert_table(sql) if sql.lstrip()[:6].upper() in ("INSERT", "REPLAC") else None
        if table in ID_TABLES and cur.rowcount == 1:
            new_id = _new_id()
            fix = f"UPDATE {table} SET id = ? WHERE rowid = last_insert_rowid()"
            self._c.execute(fix, (new_id,))
            self._stmts.append([fix, [new_id]])
            return _Cursor(cur, new_id)
        return cur

    def executemany(self, sql, seq):
        rows = list(seq)
        cur = self._c.executemany(sql, rows)
        if _is_write(sql):
            if _insert_table(sql) in ID_TABLES:
                raise RuntimeError("executemany INSERT into an id table can't be recorded; use execute()")
            self._stmts.extend([sql, _to_json(p)] for p in rows)
        return cur

    def commit(self):
        if self._stmts:
            edit_id = f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"
            body = json.dumps({"id": edit_id, "at": datetime.now(timezone.utc).isoformat(),
                               "statements": self._stmts}, ensure_ascii=False).encode()
            try:
                backend().put(edit_id + ".json", body)      # durable FIRST
            except Exception:
                self.rollback()
                raise
            self._c.execute(APPLIED_DDL)
            self._c.execute("INSERT OR IGNORE INTO web_edits_applied (edit_id, applied_at) VALUES (?, ?)",
                            (edit_id, datetime.now(timezone.utc).isoformat()))
            self._stmts = []
        self._c.commit()

    def rollback(self):
        self._stmts = []
        self._c.rollback()

    def close(self):
        if self._stmts:          # sqlite3 would silently drop uncommitted writes on close; same here
            self._stmts = []
        self._c.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    def __getattr__(self, name):
        return getattr(self._c, name)


# ---------------------------------------------------------------- replay

def apply_pending(conn, log=None, full: bool = True) -> dict:
    """Apply every stored edit this database hasn't seen, oldest first. conn = a plain sqlite3 connection.
    full=False: first read the cheap marker and skip listing when its newest edit is already applied
    (Vercel Blob free plan: ~2k list ops/month, 10k simple reads). Use full=True now and then."""
    b = backend()
    out = {"applied": 0, "failed": 0, "skipped": 0}
    if b is None:
        return out
    conn.execute(APPLIED_DDL)
    seen = {r[0] for r in conn.execute("SELECT edit_id FROM web_edits_applied")}
    if not full:
        newest = b.latest()
        if newest is None or newest[:-5] in seen:
            return out
    for name in b.names():
        edit_id = name[:-5] if name.endswith(".json") else name
        if edit_id in seen:
            out["skipped"] += 1
            continue
        edit = json.loads(b.get(name))
        now = datetime.now(timezone.utc).isoformat()
        try:
            for sql, params in edit["statements"]:
                conn.execute(sql, _from_json(params))
            conn.execute("INSERT INTO web_edits_applied (edit_id, applied_at) VALUES (?, ?)", (edit_id, now))
            conn.commit()
            out["applied"] += 1
        except Exception as e:
            conn.rollback()
            conn.execute("INSERT OR REPLACE INTO web_edits_applied (edit_id, applied_at, error) VALUES (?, ?, ?)",
                         (edit_id, now, f"{type(e).__name__}: {e}"))
            conn.commit()
            out["failed"] += 1
            if log:
                log(f"web edit {edit_id} FAILED: {type(e).__name__}: {e}")
    return out


_sync_lock = threading.Lock()
_last_sync = 0.0
_did_full = False


def refresh(get_raw_connection, every: float = 10.0):
    """Called before each request on the website: pick up edits made on other instances."""
    global _last_sync, _did_full
    if backend() is None or time.time() - _last_sync < every:
        return
    if not _sync_lock.acquire(blocking=False):
        return
    try:
        _last_sync = time.time()
        conn = get_raw_connection()
        try:
            apply_pending(conn, full=not _did_full)   # full list once per server copy, then the marker
            _did_full = True
        finally:
            conn.close()
    except Exception as e:  # never break page loads over this; next request retries
        print("web_edits.refresh failed:", type(e).__name__, e)
        _last_sync = 0.0
    finally:
        _sync_lock.release()
