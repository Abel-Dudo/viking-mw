"""SQLite 持久层。WAL 模式，单连接 + asyncio.Lock 并发控制。"""
from __future__ import annotations
import json
import sqlite3
import time
import asyncio
from contextlib import contextmanager
from pathlib import Path

from app.config import SETTINGS


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  source TEXT NOT NULL,
  kind TEXT NOT NULL,
  weight TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  refined_at INTEGER,
  refined_status TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id);
CREATE INDEX IF NOT EXISTS idx_events_unrefined ON events(refined_at) WHERE refined_at IS NULL;

CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY,
  cwd TEXT,
  started_at INTEGER,
  ended_at INTEGER,
  flushed_at INTEGER
);

CREATE TABLE IF NOT EXISTS refined (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT,
  source_event_ids TEXT,
  viking_uri TEXT,
  title TEXT,
  abstract TEXT,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refined_created ON refined(created_at);
"""


_lock = asyncio.Lock()
_conn: sqlite3.Connection | None = None


def init() -> None:
    """启动时调用一次。建表、索引、设置 WAL 模式。"""
    global _conn
    Path(SETTINGS.db_path).parent.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(SETTINGS.db_path, check_same_thread=False, isolation_level=None)
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.execute("PRAGMA synchronous=NORMAL")
    _conn.execute("PRAGMA foreign_keys=ON")
    _conn.executescript(SCHEMA)


def conn() -> sqlite3.Connection:
    if _conn is None:
        raise RuntimeError("db not initialized; call init() first")
    return _conn


@contextmanager
def cursor():
    """同步游标。所有写操作要在 async with _lock 包裹下使用。"""
    cur = conn().cursor()
    try:
        yield cur
    finally:
        cur.close()


# ---------- 高层 API ----------

async def insert_event(
    *,
    session_id: str,
    source: str,
    kind: str,
    weight: str,
    payload: dict,
) -> int:
    async with _lock:
        with cursor() as cur:
            cur.execute(
                """INSERT INTO events
                   (session_id, source, kind, weight, payload, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (session_id, source, kind, weight, json.dumps(payload, ensure_ascii=False), int(time.time())),
            )
            return cur.lastrowid


async def upsert_session(session_id: str, *, cwd: str | None = None, ended: bool = False) -> None:
    now = int(time.time())
    async with _lock:
        with cursor() as cur:
            cur.execute("SELECT session_id FROM sessions WHERE session_id=?", (session_id,))
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO sessions (session_id, cwd, started_at, ended_at) VALUES (?, ?, ?, ?)",
                    (session_id, cwd, now, now if ended else None),
                )
            elif ended:
                cur.execute(
                    "UPDATE sessions SET ended_at=? WHERE session_id=?",
                    (now, session_id),
                )


async def fetch_unrefined(session_id: str | None, limit: int) -> list[dict]:
    async with _lock:
        with cursor() as cur:
            if session_id:
                cur.execute(
                    """SELECT id, session_id, source, kind, weight, payload, created_at
                       FROM events WHERE refined_at IS NULL AND session_id=?
                       ORDER BY id ASC LIMIT ?""",
                    (session_id, limit),
                )
            else:
                cur.execute(
                    """SELECT id, session_id, source, kind, weight, payload, created_at
                       FROM events WHERE refined_at IS NULL
                       ORDER BY id ASC LIMIT ?""",
                    (limit,),
                )
            cols = [c[0] for c in cur.description]
            return [
                {**dict(zip(cols, r)), "payload": json.loads(r[5])}
                for r in cur.fetchall()
            ]


async def mark_refined(event_ids: list[int], status: str) -> None:
    if not event_ids:
        return
    now = int(time.time())
    async with _lock:
        with cursor() as cur:
            placeholders = ",".join("?" * len(event_ids))
            cur.execute(
                f"UPDATE events SET refined_at=?, refined_status=? WHERE id IN ({placeholders})",
                [now, status, *event_ids],
            )


async def insert_refined(
    *,
    session_id: str | None,
    source_event_ids: list[int],
    viking_uri: str,
    title: str,
    abstract: str,
) -> int:
    async with _lock:
        with cursor() as cur:
            cur.execute(
                """INSERT INTO refined
                   (session_id, source_event_ids, viking_uri, title, abstract, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    json.dumps(source_event_ids),
                    viking_uri,
                    title,
                    abstract,
                    int(time.time()),
                ),
            )
            return cur.lastrowid


async def search_cache(query: str, limit: int = 10) -> list[dict]:
    """简单的子串匹配 fallback（中间件不做语义检索，那是 openviking 的活儿）。"""
    q = f"%{query}%"
    async with _lock:
        with cursor() as cur:
            cur.execute(
                """SELECT id, session_id, kind, weight, payload, created_at
                   FROM events WHERE refined_at IS NULL AND payload LIKE ?
                   ORDER BY id DESC LIMIT ?""",
                (q, limit),
            )
            cols = [c[0] for c in cur.description]
            return [
                {**dict(zip(cols, r)), "payload": json.loads(r[4])}
                for r in cur.fetchall()
            ]


async def stats() -> dict:
    async with _lock:
        with cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM events")
            total_events = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM events WHERE refined_at IS NULL")
            unrefined = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM sessions")
            sessions = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM refined")
            refined = cur.fetchone()[0]
            return {
                "events_total": total_events,
                "events_unrefined": unrefined,
                "sessions": sessions,
                "refined": refined,
            }


async def cleanup_old_events(retention_days: int) -> int:
    cutoff = int(time.time()) - retention_days * 86400
    async with _lock:
        with cursor() as cur:
            cur.execute(
                "DELETE FROM events WHERE refined_at IS NOT NULL AND refined_at < ?",
                (cutoff,),
            )
            return cur.rowcount
