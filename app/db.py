"""Tiny SQLite store for shares."""
import json
import sqlite3
import threading
import time

from . import config

_lock = threading.Lock()
_conn = sqlite3.connect(config.DATA_DIR / "jshare.db", check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.execute("PRAGMA journal_mode=WAL")
_conn.execute(
    """
    CREATE TABLE IF NOT EXISTS shares (
        token       TEXT PRIMARY KEY,
        kind        TEXT NOT NULL,          -- video | audio | image
        src_path    TEXT NOT NULL,          -- relative to MEDIA_DIR
        title       TEXT NOT NULL,
        created_at  REAL NOT NULL,
        expires_at  REAL,                   -- NULL = never
        status      TEXT NOT NULL,          -- queued | processing | ready | error
        progress    REAL NOT NULL DEFAULT 0,
        error       TEXT,
        mode        TEXT,                   -- direct | remux | transcode | audio | image
        width       INTEGER,
        height      INTEGER,
        duration    REAL,
        size        INTEGER,                -- bytes of the served file
        thumb_w     INTEGER,
        thumb_h     INTEGER,
        preview     TEXT,                   -- 'preview' | 'video' (reuse main file) | NULL
        options     TEXT NOT NULL DEFAULT '{}',
        views       INTEGER NOT NULL DEFAULT 0
    )
    """
)
_cols = {r[1] for r in _conn.execute("PRAGMA table_info(shares)")}
if "meta" not in _cols:  # added in v1.1: movie/TV/anime info
    _conn.execute("ALTER TABLE shares ADD COLUMN meta TEXT")
_conn.commit()

FIELDS = {
    "kind", "src_path", "title", "expires_at", "status", "progress", "error", "mode",
    "width", "height", "duration", "size", "thumb_w", "thumb_h", "preview", "options", "views", "meta",
}


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    d["options"] = json.loads(d.get("options") or "{}")
    d["meta"] = json.loads(d["meta"]) if d.get("meta") else None
    return d


def create(token: str, kind: str, src_path: str, title: str, expires_at: float | None, options: dict) -> dict:
    with _lock:
        _conn.execute(
            "INSERT INTO shares (token, kind, src_path, title, created_at, expires_at, status, options) "
            "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)",
            (token, kind, src_path, title, time.time(), expires_at, json.dumps(options)),
        )
        _conn.commit()
    return get(token)


def get(token: str) -> dict | None:
    with _lock:
        return _row(_conn.execute("SELECT * FROM shares WHERE token = ?", (token,)).fetchone())


def get_live(token: str) -> dict | None:
    """A share that exists and has not expired."""
    s = get(token)
    if not s or (s["expires_at"] and s["expires_at"] < time.time()):
        return None
    return s


def all_shares() -> list[dict]:
    with _lock:
        return [_row(r) for r in _conn.execute("SELECT * FROM shares ORDER BY created_at DESC").fetchall()]


def update(token: str, **fields) -> None:
    bad = set(fields) - FIELDS
    if bad:
        raise ValueError(f"unknown fields {bad}")
    for k in ("options", "meta"):
        if k in fields and fields[k] is not None and not isinstance(fields[k], str):
            fields[k] = json.dumps(fields[k])
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock:
        _conn.execute(f"UPDATE shares SET {cols} WHERE token = ?", (*fields.values(), token))
        _conn.commit()


def add_view(token: str) -> None:
    with _lock:
        _conn.execute("UPDATE shares SET views = views + 1 WHERE token = ?", (token,))
        _conn.commit()


def delete(token: str) -> None:
    with _lock:
        _conn.execute("DELETE FROM shares WHERE token = ?", (token,))
        _conn.commit()


def expired_tokens() -> list[str]:
    with _lock:
        rows = _conn.execute(
            "SELECT token FROM shares WHERE expires_at IS NOT NULL AND expires_at < ?", (time.time(),)
        ).fetchall()
    return [r["token"] for r in rows]


def pending_tokens() -> list[str]:
    with _lock:
        rows = _conn.execute(
            "SELECT token FROM shares WHERE status IN ('queued', 'processing') ORDER BY created_at"
        ).fetchall()
    return [r["token"] for r in rows]
