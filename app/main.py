"""FastAPI 应用入口。"""
from __future__ import annotations
import asyncio
import logging

from fastapi import FastAPI

from app import db, errors
from app.config import SETTINGS
from app.mcp_proxy import router as mcp_router
from app.hooks import router as hooks_router
from app.ops import router as ops_router


def _setup_logging() -> None:
    level = getattr(logging, SETTINGS.log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
    )


_setup_logging()
log = logging.getLogger("viking-mw")


app = FastAPI(title="viking-mw", version="0.1.0")
errors.install(app)
app.include_router(mcp_router)
app.include_router(hooks_router)
app.include_router(ops_router)


@app.on_event("startup")
async def startup():
    db.init()
    log.info("viking-mw started, db at %s", SETTINGS.db_path)
    # 启动周期 refiner
    from app.refiner import periodic_loop
    asyncio.create_task(periodic_loop())


@app.get("/")
async def root():
    return {
        "service": "viking-mw",
        "version": "0.1.0",
        "endpoints": {
            "mcp": "POST /mcp",
            "hooks": "POST /hook/{session-start,prompt-submit,post-tool-use,stop,session-end,pre-compact}",
            "ops": "GET /health, /stats, /events, /refined; POST /flush",
        },
    }
