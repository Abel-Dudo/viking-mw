"""运维端点：health / stats / flush / events / refined。"""
from __future__ import annotations
import json
import logging
import sqlite3

import httpx
from fastapi import APIRouter, Query

from app import db
from app.config import SETTINGS
from app.errors import ok, degraded
from app.upstream import health as upstream_health, OpenvikingUnavailable
from app.refiner import manual_flush


log = logging.getLogger("viking-mw.ops")
router = APIRouter()


@router.get("/health")
async def health():
    upstream = {"status": "unknown"}
    try:
        upstream = {"status": "ok", **(await upstream_health())}
    except OpenvikingUnavailable as e:
        upstream = {"status": "down", "error": str(e)}

    refiner = {"status": "unknown"}
    # 仅做轻量 TCP 可达性探测（不真实调 LLM, 避免累积时延 + 浪费 token）
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            r = await client.get(SETTINGS.refiner_backend, follow_redirects=False)
            # cli-proxy-api 根路径通常 404 + json,只要有响应就算通
            refiner = {
                "status": "reachable" if r.status_code < 500 else f"http_{r.status_code}",
                "model": SETTINGS.refiner_model,
                "note": "TCP only; real LLM call happens in refiner batches",
            }
    except httpx.HTTPError as e:
        refiner = {"status": "down", "error": f"{type(e).__name__}: {e}"}

    return ok(
        viking_mw="ok",
        openviking=upstream,
        refiner=refiner,
    )


@router.get("/stats")
async def stats():
    return ok(**(await db.stats()))


@router.post("/flush")
async def flush(session_id: str | None = Query(default=None)):
    result = await manual_flush(session_id)
    return ok(**result)


@router.get("/events")
async def list_events(
    session: str | None = Query(default=None),
    limit: int = Query(default=50, le=500),
    unrefined_only: bool = Query(default=False),
):
    """列原始 events。"""
    cur = db.conn().cursor()
    where = []
    args: list = []
    if session:
        where.append("session_id=?")
        args.append(session)
    if unrefined_only:
        where.append("refined_at IS NULL")
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    cur.execute(
        f"""SELECT id, session_id, source, kind, weight, payload, created_at, refined_at, refined_status
            FROM events {where_sql} ORDER BY id DESC LIMIT ?""",
        [*args, limit],
    )
    cols = [c[0] for c in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        try:
            d["payload"] = json.loads(d["payload"])
        except Exception:
            pass
        rows.append(d)
    cur.close()
    return ok(count=len(rows), events=rows)


@router.get("/refined")
async def list_refined(
    since: int | None = Query(default=None, description="unix epoch seconds"),
    limit: int = Query(default=50, le=500),
):
    """列已落盘的精选记忆回执。"""
    cur = db.conn().cursor()
    where_sql = "WHERE created_at >= ?" if since else ""
    args = [since] if since else []
    cur.execute(
        f"""SELECT id, session_id, source_event_ids, viking_uri, title, abstract, created_at
            FROM refined {where_sql} ORDER BY id DESC LIMIT ?""",
        [*args, limit],
    )
    cols = [c[0] for c in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        try:
            d["source_event_ids"] = json.loads(d["source_event_ids"]) if d["source_event_ids"] else []
        except Exception:
            pass
        rows.append(d)
    cur.close()
    return ok(count=len(rows), refined=rows)
